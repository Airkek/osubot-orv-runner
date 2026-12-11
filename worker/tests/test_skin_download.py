import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import renderer


class SkinDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.destination = Path(self.directory.name) / "skin.osk"
        self.manager = renderer.Renderer(Path(self.directory.name))
        self.calls = 0
        self.release = asyncio.Event()
        self.addCleanup(self.release.set)

    async def serve(self, handler):
        app = web.Application()
        app.router.add_get("/skin", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        self.addAsyncCleanup(self.unblock)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/skin"

    async def unblock(self):
        self.release.set()

    async def test_stalled_body_retries_and_only_publishes_complete_archive(self):
        archive = b"PK\x03\x04complete archive"

        async def handler(request):
            self.calls += 1
            if self.calls == 1:
                response = web.StreamResponse()
                await response.prepare(request)
                await response.write(b"PK\x03\x04partial")
                await self.release.wait()
                return response
            self.assertFalse(self.destination.exists())
            return web.Response(body=archive)

        url = await self.serve(handler)
        with patch.object(
            renderer,
            "SKIN_DOWNLOAD_TIMEOUT",
            aiohttp.ClientTimeout(total=1, sock_read=0.1),
        ):
            await asyncio.wait_for(
                self.manager._download_skin_archive(url, self.destination), 3
            )
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.destination.read_bytes(), archive)
        self.assertFalse(self.destination.with_suffix(".osk.part").exists())

    async def test_repeated_stall_has_useful_error_and_removes_partial_file(self):
        async def handler(request):
            self.calls += 1
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(b"PK\x03\x04partial")
            await self.release.wait()
            return response

        url = await self.serve(handler)
        with patch.object(
            renderer,
            "SKIN_DOWNLOAD_TIMEOUT",
            aiohttp.ClientTimeout(total=1, sock_read=0.1),
        ):
            with self.assertRaisesRegex(
                renderer.RenderException, "Skin download timed out after 2 attempts"
            ):
                await asyncio.wait_for(
                    self.manager._download_skin_archive(url, self.destination), 3
                )
        self.assertEqual(self.calls, 2)
        self.assertFalse(self.destination.exists())
        self.assertFalse(self.destination.with_suffix(".osk.part").exists())

    async def test_nonexistent_skin_fails_without_retry(self):
        async def handler(request):
            self.calls += 1
            return web.Response(status=404)

        url = await self.serve(handler)
        with self.assertRaisesRegex(
            renderer.RenderException, "This skin does not exist"
        ):
            await self.manager._download_skin_archive(url, self.destination)
        self.assertEqual(self.calls, 1)

    async def test_html_success_response_is_rejected(self):
        async def handler(request):
            return web.Response(text="<html>upstream error</html>")

        url = await self.serve(handler)
        with self.assertRaisesRegex(renderer.RenderException, "invalid archive"):
            await self.manager._download_skin_archive(url, self.destination)
        self.assertFalse(self.destination.exists())

    async def test_server_error_retries_before_success(self):
        async def handler(request):
            self.calls += 1
            return (
                web.Response(status=503)
                if self.calls == 1
                else web.Response(body=b"PK\x03\x04archive")
            )

        url = await self.serve(handler)
        await self.manager._download_skin_archive(url, self.destination)
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.destination.read_bytes(), b"PK\x03\x04archive")

    async def test_cancellation_removes_partial_file(self):
        async def handler(request):
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(b"PK\x03\x04partial")
            await self.release.wait()
            return response

        url = await self.serve(handler)
        task = asyncio.create_task(
            self.manager._download_skin_archive(url, self.destination)
        )
        try:
            async with asyncio.timeout(3):
                while not self.destination.with_suffix(".osk.part").exists():
                    await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(self.destination.exists())
            self.assertFalse(self.destination.with_suffix(".osk.part").exists())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
