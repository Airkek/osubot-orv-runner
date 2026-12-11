import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main
from server import RenderBroker


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.broker = RenderBroker(self.root / "data", lease_seconds=30)
        self.broker.timeout_seconds = 1800
        self.broker.max_attempts = 3
        self.now = 1000
        clock = patch("server.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        for name, value in (
            ("render_manager", self.broker),
            ("TEMP_DIR", str(self.root / "incoming")),
            ("WORKER_TOKEN", "secret"),
        ):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.auth = {
            "Authorization": "Bearer secret",
            "X-Worker-ID": "00000000-0000-0000-0000-000000000001",
        }

    def available(self):
        response = self.client.get("/available")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_available_is_false_without_workers_even_with_queued_jobs(self):
        self.assertEqual(self.available(), "0")
        self.submit()
        self.assertEqual(self.available(), "0")

    def test_idle_polling_marks_worker_active_and_renews_presence(self):
        self.assertEqual(
            self.client.post("/workers/jobs/claim", headers=self.auth).status_code, 204
        )
        self.assertEqual(self.available(), "1")
        self.now += 20
        self.client.post("/workers/jobs/claim", headers=self.auth)
        self.now += 20
        self.assertEqual(self.available(), "1")
        self.now += 10
        self.assertEqual(self.available(), "0")

    def test_busy_worker_heartbeat_renews_presence_without_polling(self):
        render_id = self.submit()
        _, headers = self.claim()
        self.now += 20
        self.client.post(f"/workers/jobs/{render_id}/heartbeat", headers=headers)
        self.now += 20
        self.assertEqual(self.available(), "1")
        self.now += 10
        self.assertEqual(self.available(), "0")

    def test_expired_job_heartbeat_cannot_reactivate_worker(self):
        render_id = self.submit()
        _, headers = self.claim()
        self.now += 31
        response = self.client.post(
            f"/workers/jobs/{render_id}/heartbeat", headers=headers
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.available(), "0")

    def test_disconnect_removes_only_that_worker_and_is_idempotent(self):
        other = {**self.auth, "X-Worker-ID": "00000000-0000-0000-0000-000000000002"}
        for headers in (self.auth, other):
            self.client.post("/workers/jobs/claim", headers=headers)
        self.client.post("/workers/disconnect", headers=self.auth)
        self.assertEqual(self.available(), "1")
        for retry in range(2):
            self.assertEqual(
                self.client.post("/workers/disconnect", headers=other).status_code, 200
            )
            self.assertEqual(self.available(), "0")

    def test_unauthenticated_requests_cannot_mark_worker_active_or_disconnect_it(self):
        self.client.post(
            "/workers/jobs/claim", headers={"X-Worker-ID": self.auth["X-Worker-ID"]}
        )
        self.assertEqual(self.available(), "0")
        self.client.post("/workers/jobs/claim", headers=self.auth)
        response = self.client.post(
            "/workers/disconnect", headers={"X-Worker-ID": self.auth["X-Worker-ID"]}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.available(), "1")

    def test_malformed_worker_id_does_not_mark_worker_active(self):
        response = self.client.post(
            "/workers/jobs/claim", headers={**self.auth, "X-Worker-ID": "invalid"}
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.available(), "0")

    def test_worker_presence_survives_broker_restart_and_expires(self):
        self.client.post("/workers/jobs/claim", headers=self.auth)
        restarted = RenderBroker(self.broker.directory, lease_seconds=30)
        self.assertTrue(restarted.has_active_workers())
        self.now += 30
        self.assertFalse(restarted.has_active_workers())

    def submit(self):
        response = self.client.post(
            "/renders",
            files={"replayFile": ("replay.osr", b"replay")},
            data={"skin": "12"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["renderID"]

    def claim(self):
        response = self.client.post("/workers/jobs/claim", headers=self.auth)
        self.assertEqual(response.status_code, 200, response.text)
        job = response.json()
        headers = {**self.auth, "X-Lease-Token": job["leaseToken"]}
        return job, headers

    def complete(self, render_id, headers, content=b"video"):
        return self.client.post(
            f"/workers/jobs/{render_id}/complete",
            headers=headers,
            files={"video": ("result.mp4", content)},
        )

    def status(self, render_id):
        return self.client.get(f"/status/{render_id}").json()

    def test_public_api_and_input_transfer(self):
        render_id = self.submit()
        self.assertEqual(self.status(render_id), "render\nin queue")
        self.assertEqual(self.client.get(f"/renders/{render_id}").status_code, 404)
        job, headers = self.claim()
        self.assertEqual(job["renderID"], render_id)
        self.assertEqual(job["skin"], "12")
        self.assertFalse(job["customSkin"])
        self.assertEqual(self.status(render_id), "render")
        self.assertEqual(
            self.client.get(
                f"/workers/jobs/{render_id}/replay", headers=headers
            ).content,
            b"replay",
        )
        config = self.client.get(
            f"/workers/jobs/{render_id}/config", headers=headers
        ).json()
        self.assertEqual(config["record_options"]["resolution"], "1280x720")
        self.assertEqual(self.complete(render_id, headers).status_code, 200)
        self.assertEqual(self.status(render_id), "done")
        self.assertEqual(self.client.get(f"/renders/{render_id}").content, b"video")
        self.assertFalse(list((self.root / "incoming").iterdir()))

    def test_worker_death_requeues_and_fences_old_worker(self):
        render_id = self.submit()
        first, old = self.claim()
        self.now += 31
        second, current = self.claim()
        self.assertEqual(second["renderID"], first["renderID"])
        self.assertNotEqual(second["leaseToken"], first["leaseToken"])
        self.assertEqual(self.complete(render_id, old).status_code, 409)
        for action in ("heartbeat", "release"):
            self.assertEqual(
                self.client.post(
                    f"/workers/jobs/{render_id}/{action}", headers=old
                ).status_code,
                409,
            )
        self.assertEqual(
            self.client.post(
                f"/workers/jobs/{render_id}/fail", headers=old, json={"error": "stale"}
            ).status_code,
            409,
        )
        self.assertEqual(self.complete(render_id, current).status_code, 200)
        self.assertEqual(self.status(render_id), "done")

    def test_heartbeat_extends_lease(self):
        render_id = self.submit()
        _, headers = self.claim()
        self.now += 20
        self.assertEqual(
            self.client.post(
                f"/workers/jobs/{render_id}/heartbeat", headers=headers
            ).status_code,
            200,
        )
        self.now += 20
        self.assertEqual(
            self.client.post("/workers/jobs/claim", headers=self.auth).status_code, 204
        )
        self.assertEqual(self.complete(render_id, headers).status_code, 200)

    def test_graceful_release_and_attempt_limit(self):
        render_id = self.submit()
        for attempt in range(3):
            _, headers = self.claim()
            self.assertEqual(
                self.client.post(
                    f"/workers/jobs/{render_id}/release", headers=headers
                ).status_code,
                200,
            )
        self.assertTrue(self.status(render_id).startswith("fail\nWorker lost"))
        self.assertEqual(
            self.client.post("/workers/jobs/claim", headers=self.auth).status_code, 204
        )
        self.assertEqual(
            (
                self.broker.directory / "failed_replays" / str(render_id) / "replay.osr"
            ).read_bytes(),
            b"replay",
        )

    def test_repeated_worker_deaths_eventually_fail(self):
        render_id = self.submit()
        for attempt in range(3):
            self.claim()
            self.now += 31
        self.broker.maintain()
        self.assertTrue(self.status(render_id).startswith("fail\nWorker lost"))

    def test_server_deadline_overrides_continuing_heartbeats(self):
        self.broker.timeout_seconds = 25
        render_id = self.submit()
        _, headers = self.claim()
        self.now += 20
        self.assertEqual(
            self.client.post(
                f"/workers/jobs/{render_id}/heartbeat", headers=headers
            ).status_code,
            200,
        )
        self.now += 6
        self.assertEqual(self.complete(render_id, headers).status_code, 409)
        second, _ = self.claim()
        self.assertEqual(second["renderID"], render_id)

    def test_server_restart_preserves_queue_active_lease_and_result(self):
        render_id = self.submit()
        pending = self.submit()
        _, headers = self.claim()
        restarted = RenderBroker(self.broker.directory, lease_seconds=30)
        with patch.object(main, "render_manager", restarted):
            self.assertEqual(self.status(render_id), "render")
            self.assertEqual(self.status(pending), "render\nin queue")
            self.assertEqual(self.complete(render_id, headers).status_code, 200)
        restarted_again = RenderBroker(self.broker.directory)
        self.assertEqual(restarted_again.get_status(render_id), "done")
        self.assertEqual(restarted_again.result_path(render_id).read_bytes(), b"video")
        self.assertGreater(self.submit(), pending)

    def test_duplicate_delivery_does_not_replace_accepted_result(self):
        render_id = self.submit()
        _, headers = self.claim()
        self.assertEqual(self.complete(render_id, headers).status_code, 200)
        self.assertEqual(
            self.complete(render_id, headers, b"different").status_code, 200
        )
        self.assertEqual(self.client.get(f"/renders/{render_id}").content, b"video")

    def test_failure_delivery_is_idempotent_and_keeps_logs_on_server(self):
        render_id = self.submit()
        _, headers = self.claim()
        for retry in range(2):
            response = self.client.post(
                f"/workers/jobs/{render_id}/fail",
                headers=headers,
                json={
                    "error": "Renderer error: unsupported mod",
                    "log": "stdout\nstderr",
                },
            )
            self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.status(render_id), "fail\nRenderer error: unsupported mod"
        )
        directory = self.broker.directory / "failed_replays" / str(render_id)
        self.assertEqual((directory / "replay.osr").read_bytes(), b"replay")
        self.assertIn("stdout\nstderr", (directory / "log.txt").read_text())
        self.assertEqual(self.client.get(f"/renders/{render_id}").status_code, 404)

    def test_expired_result_removed_but_render_ids_never_reused(self):
        render_id = self.submit()
        _, headers = self.claim()
        self.complete(render_id, headers)
        self.now += 901
        self.assertEqual(self.status(render_id), "not found")
        self.assertEqual(self.client.get(f"/renders/{render_id}").status_code, 404)
        self.assertGreater(self.submit(), render_id)

    def test_worker_auth_and_unknown_jobs(self):
        self.assertEqual(self.client.post("/workers/jobs/claim").status_code, 401)
        with patch.object(main, "WORKER_TOKEN", ""):
            self.assertEqual(
                self.client.post("/workers/jobs/claim", headers=self.auth).status_code,
                503,
            )
        self.assertEqual(
            self.client.post(
                "/workers/jobs/123/heartbeat",
                headers={**self.auth, "X-Lease-Token": "unknown"},
            ).status_code,
            404,
        )

    def test_empty_result_keeps_job_active(self):
        render_id = self.submit()
        _, headers = self.claim()
        self.assertEqual(self.complete(render_id, headers, b"").status_code, 400)
        self.assertEqual(self.status(render_id), "render")
        self.assertFalse(list(self.broker.directory.glob("jobs/*/*.upload")))

    def test_parallel_workers_get_different_jobs(self):
        ids = {self.submit() for _ in range(8)}
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = list(pool.map(lambda _: self.broker.claim(), range(8)))
        self.assertEqual({job["renderID"] for job in jobs}, ids)
        self.assertIsNone(self.broker.claim())

    def test_lease_expiring_during_upload_rejects_result(self):
        render_id = self.submit()
        first, _ = self.claim()
        path = self.broker.upload_path(render_id, first["leaseToken"])
        path.write_bytes(b"partial")
        self.now += 31
        self.claim()
        self.assertFalse(path.exists())
        path.write_bytes(b"late video")
        with self.assertRaises(main.HTTPException) as error:
            self.broker.complete(render_id, first["leaseToken"], path)
        self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
