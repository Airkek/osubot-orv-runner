import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import renderer


class ParallelRenderTests(unittest.IsolatedAsyncioTestCase):
    async def render(self, parallel):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            manager = renderer.Renderer(directory, parallel=parallel)
            manager.output_directory.mkdir()
            manager.process_replay_file = AsyncMock(return_value=(None, None))
            commands = []

            async def run(cmd, timeout, env=None):
                commands.append(cmd)
                Path(cmd[cmd.index("-O") + 1]).write_bytes(b"video")
                if parallel > 1:
                    self.assertEqual(
                        env["TMPDIR"], str(manager.temp_directory.resolve())
                    )
                    self.assertTrue(Path(env["TMPDIR"]).is_dir())
                    self.assertEqual(env.get("PATH"), os.environ.get("PATH"))
                else:
                    self.assertIsNone(env)
                return (
                    b"[VA-API] CQP 26\n[Parallel] 200 frames, 2 video workers\n",
                    b"",
                    SimpleNamespace(returncode=0),
                    False,
                )

            with (
                patch.object(renderer, "run_with_timeout", side_effect=run),
                self.assertLogs(renderer.logger, level="INFO") as logs,
            ):
                result = await manager.render(
                    1, "replay.osr", "config.json", None, False
                )
            self.assertEqual(result.read_bytes(), b"video")
            self.assertTrue(any("[VA-API]" in line for line in logs.output))
            self.assertTrue(any("[Parallel]" in line for line in logs.output))
            return commands[0]

    async def test_parallel_two_reaches_cli_with_job_scoped_temporary_files(self):
        cmd = await self.render(2)
        self.assertEqual(cmd[cmd.index("--parallel") + 1], "2")

    async def test_default_single_process_keeps_existing_cli(self):
        self.assertNotIn("--parallel", await self.render(1))


if __name__ == "__main__":
    unittest.main()
