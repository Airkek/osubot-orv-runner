import asyncio
import json
import socket
import sys
import tempfile
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server/src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker/src"))
import main
import renderer
from server import RenderBroker

from worker import LeaseLost, Worker


class WorkerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.broker = RenderBroker(self.root / "data", lease_seconds=3)
        for name, value in (
            ("render_manager", self.broker),
            ("TEMP_DIR", str(self.root / "incoming")),
            ("WORKER_TOKEN", "secret"),
        ):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        self.server = uvicorn.Server(
            uvicorn.Config(main.app, log_level="error", lifespan="off")
        )
        self.server_task = asyncio.create_task(self.server.serve(sockets=[listener]))
        while not self.server.started:
            if self.server_task.done():
                await self.server_task
            await asyncio.sleep(0.01)
        self.addAsyncCleanup(self.stop_server)
        self.worker = Worker(self.url, "secret", directory=self.root / "work")
        self.session = aiohttp.ClientSession(headers=self.worker.headers)
        self.addAsyncCleanup(self.session.close)

    async def stop_server(self):
        self.server.should_exit = True
        await self.server_task

    async def submit(self):
        data = aiohttp.FormData()
        data.add_field("replayFile", b"replay", filename="replay.osr")
        async with self.session.post(f"{self.url}/renders", data=data) as response:
            self.assertEqual(response.status, 200)
            return (await response.json())["renderID"]

    async def available(self):
        async with self.session.get(f"{self.url}/available") as response:
            self.assertEqual(response.status, 200)
            return await response.json()

    async def test_idle_worker_is_available_and_shutdown_disconnects_it(self):
        self.assertEqual(await self.available(), "0")
        task = asyncio.create_task(self.worker.run())
        try:
            async with asyncio.timeout(5):
                while await self.available() != "1":
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.assertEqual(await self.available(), "0")

    async def test_worker_downloads_renders_and_uploads_over_http(self):
        render_id = await self.submit()

        async def render(instance, job_id, replay, config, skin, custom_skin):
            self.assertEqual(Path(replay).read_bytes(), b"replay")
            self.assertEqual(
                json.loads(Path(config).read_text())["ffmpeg_options"]["video_encoder"],
                "h264_nvenc",
            )
            result = instance.output_directory / f"{job_id}.mp4"
            result.write_bytes(b"video-from-worker")
            return result

        with patch.object(renderer.Renderer, "render", render):
            self.assertTrue(await self.worker.run_once(self.session))
        self.assertEqual(self.broker.get_status(render_id), "done")
        self.assertEqual(
            self.broker.result_path(render_id).read_bytes(), b"video-from-worker"
        )
        self.assertFalse(list(self.worker.directory.iterdir()))
        self.assertFalse(await self.worker.run_once(self.session))

    async def test_worker_sends_renderer_failure_with_diagnostics(self):
        render_id = await self.submit()
        error = renderer.RenderException(
            "Renderer error: unsupported mod", b"stdout", b"stderr"
        )
        with patch.object(renderer.Renderer, "render", AsyncMock(side_effect=error)):
            await self.worker.run_once(self.session)
        self.assertEqual(self.broker.get_status(render_id), f"fail\n{error}")
        failure = self.broker.directory / "failed_replays" / str(render_id)
        self.assertEqual((failure / "replay.osr").read_bytes(), b"replay")
        self.assertIn("stderr", (failure / "log.txt").read_text())

    async def test_amd_worker_passes_native_vaapi_config_and_parallel_count(self):
        render_id = await self.submit()
        worker = Worker(
            self.url, "secret", backend="amd", directory=self.root / "amd", parallel=2
        )

        async def render(instance, job_id, replay, config_path, skin, custom_skin):
            self.assertEqual(instance.parallel, 2)
            config = json.loads(Path(config_path).read_text())
            self.assertEqual(config["ffmpeg_options"]["mode"], "Vaapi")
            self.assertEqual(
                config["ffmpeg_options"]["video_rate_control"], "ConstantQuantizer"
            )
            self.assertEqual(config["ffmpeg_options"]["video_quality"], 26)
            self.assertEqual(config["ffmpeg_options"]["ffmpeg_executable"], "ffmpeg")
            self.assertEqual(config["output_options"]["pixel_format"], "NV12")
            result = instance.output_directory / f"{job_id}.mp4"
            result.write_bytes(b"native-vaapi")
            return result

        with patch.object(renderer.Renderer, "render", render):
            await worker.run_once(self.session)
        self.assertEqual(self.broker.get_status(render_id), "done")
        self.assertEqual(
            self.broker.result_path(render_id).read_bytes(), b"native-vaapi"
        )

    async def test_shutdown_cancels_render_and_releases_job(self):
        render_id = await self.submit()
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def render(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch.object(renderer.Renderer, "render", render):
            task = asyncio.create_task(self.worker.run_once(self.session))
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.broker.get_status(render_id), "render\nin queue")
        self.assertFalse(list(self.worker.directory.iterdir()))

    async def test_heartbeat_keeps_long_render_alive(self):
        render_id = await self.submit()

        async def render(instance, *args):
            await asyncio.sleep(3.3)
            self.assertIsNone(self.broker.claim())
            self.assertEqual(await self.available(), "1")
            result = instance.output_directory / "result.mp4"
            result.write_bytes(b"long-render")
            return result

        with patch.object(renderer.Renderer, "render", render):
            await self.worker.run_once(self.session)
        self.assertEqual(self.broker.get_status(render_id), "done")

    async def test_lost_completion_response_does_not_requeue_accepted_result(self):
        render_id = await self.submit()
        complete = self.broker.complete
        calls = 0

        def accept_then_disconnect(*args):
            nonlocal calls
            complete(*args)
            calls += 1
            if calls == 1:
                raise main.HTTPException(503, "Response lost after accepting video")

        async def render(instance, *args):
            result = instance.output_directory / "result.mp4"
            result.write_bytes(b"accepted")
            return result

        with (
            patch.object(renderer.Renderer, "render", render),
            patch.object(self.broker, "complete", accept_then_disconnect),
        ):
            with suppress(LeaseLost):
                await self.worker.run_once(self.session)
        self.assertEqual(self.broker.get_status(render_id), "done")
        self.assertEqual(self.broker.result_path(render_id).read_bytes(), b"accepted")

    async def test_revoked_lease_stops_active_renderer(self):
        render_id = await self.submit()
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def render(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch.object(renderer.Renderer, "render", render):
            task = asyncio.create_task(self.worker.run_once(self.session))
            await asyncio.wait_for(started.wait(), 5)
            with self.broker.database() as db:
                token = db.execute(
                    "SELECT token FROM jobs WHERE id = ?", (render_id,)
                ).fetchone()["token"]
            self.broker.release(render_id, token)
            reassigned = self.broker.claim()
            with self.assertRaises(LeaseLost):
                await asyncio.wait_for(task, 5)
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.broker.get_status(render_id), "render")
        self.assertEqual(
            self.broker.input_path(
                render_id, reassigned["leaseToken"], "replay"
            ).read_bytes(),
            b"replay",
        )

    async def test_temporary_upload_failure_retries_the_entire_video(self):
        render_id = await self.submit()
        complete = self.broker.complete
        attempts = []

        def fail_first_upload(job_id, token, upload_path):
            attempts.append(upload_path.read_bytes())
            if len(attempts) == 1:
                raise main.HTTPException(503, "Temporary storage outage")
            complete(job_id, token, upload_path)

        async def render(instance, *args):
            result = instance.output_directory / "result.mp4"
            result.write_bytes(b"entire-video")
            return result

        with (
            patch.object(renderer.Renderer, "render", render),
            patch.object(self.broker, "complete", fail_first_upload),
        ):
            await self.worker.run_once(self.session)
        self.assertEqual(attempts, [b"entire-video", b"entire-video"])
        self.assertEqual(self.broker.get_status(render_id), "done")

    async def test_missing_heartbeats_stop_work_after_local_deadline(self):
        render_id = await self.submit()
        stopped = asyncio.Event()

        async def render(*args):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with (
            patch.object(renderer.Renderer, "render", render),
            patch.object(
                self.broker,
                "heartbeat",
                side_effect=main.HTTPException(503, "Server unavailable"),
            ),
        ):
            with self.assertRaises(LeaseLost):
                await asyncio.wait_for(self.worker.run_once(self.session), 6)
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.broker.get_status(render_id), "render\nin queue")


if __name__ == "__main__":
    unittest.main()
