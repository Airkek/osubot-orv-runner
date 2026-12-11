import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import renderer


class ViewerEnvironmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_viewer_subprocess_inherits_api_v2_credentials(self):
        with patch.dict(
            os.environ, OSU_API_CLIENT_ID="12345", OSU_API_CLIENT_SECRET="test-secret"
        ):
            stdout, stderr, process, timed_out = await renderer.run_with_timeout(
                [
                    sys.executable,
                    "-c",
                    "import os; print(os.environ['OSU_API_CLIENT_ID']); print(os.environ['OSU_API_CLIENT_SECRET'])",
                ],
                timeout=10,
            )
        self.assertFalse(timed_out)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout.splitlines(), [b"12345", b"test-secret"])


class RenderDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_preserves_output_and_saves_it_in_failure_log(self):
        stdout, stderr, process, timed_out = await renderer.run_with_timeout(
            [
                sys.executable,
                "-c",
                (
                    "import sys, time; "
                    "print('renderer stdout', flush=True); "
                    "print('renderer stderr', file=sys.stderr, flush=True); "
                    "time.sleep(60)"
                ),
            ],
            timeout=1,
        )
        self.assertTrue(timed_out)
        self.assertIsNotNone(process.returncode)
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(stdout, b"renderer stdout\n")
        self.assertEqual(stderr, b"renderer stderr\n")
        log = await self.save_error(
            renderer.RenderException("Renderer timed out", stdout, stderr)
        )
        self.assertIn(b"STDOUT=====================\n\nrenderer stdout\n", log)
        self.assertIn(b"STDERR=====================\n\nrenderer stderr\n", log)

    async def test_failure_log_marks_empty_streams(self):
        log = await self.save_error(
            renderer.RenderException("Renderer timed out", b"", b"")
        )
        self.assertIn(b"STDOUT=====================\n\n(empty)\n", log)
        self.assertIn(b"STDERR=====================\n\n(empty)\n", log)

    async def save_error(self, error):
        return renderer.format_render_error(error).encode()


class ProcessCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_kills_renderer_and_its_child(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "pids"
            script = (
                "import subprocess, sys, os, time; "
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                "open(sys.argv[1], 'w').write(str(os.getpid()) + ' ' + str(p.pid)); "
                "time.sleep(60)"
            )
            task = asyncio.create_task(
                renderer.run_with_timeout(
                    [sys.executable, "-c", script, str(marker)], 60
                )
            )
            try:
                async with asyncio.timeout(5):
                    while not marker.exists() or len(marker.read_text().split()) != 2:
                        await asyncio.sleep(0.01)
                parent, child = map(int, marker.read_text().split())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                for pid in (parent, child):
                    async with asyncio.timeout(5):
                        while True:
                            try:
                                os.kill(pid, 0)
                            except ProcessLookupError:
                                break
                            await asyncio.sleep(0.01)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
