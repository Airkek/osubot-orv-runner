import asyncio
import json
import logging
import os
import shutil
import signal
import tempfile
import time
import uuid
from contextlib import nullcontext, suppress
from pathlib import Path

import aiofiles
import aiohttp

from renderer import Renderer, format_render_error, parse_parallel

logger = logging.getLogger("orv.worker")


class LeaseLost(Exception):
    pass


def amd_video_quality():
    try:
        quality = int(os.getenv("AMD_VIDEO_QUALITY", "26"))
    except ValueError:
        raise ValueError("AMD_VIDEO_QUALITY must be an integer from 1 to 51") from None
    if not 1 <= quality <= 51:
        raise ValueError("AMD_VIDEO_QUALITY must be an integer from 1 to 51")
    return quality


def configure_encoder(config, backend):
    options = config["ffmpeg_options"]
    if backend == "amd":
        options.update(
            mode="Vaapi",
            libraries_path="",
            ffmpeg_executable="ffmpeg",
            video_encoder="h264_vaapi",
            video_encoder_preset="",
            video_rate_control="ConstantQuantizer",
            video_quality=amd_video_quality(),
            video_encoder_bitrate=None,
            video_encoder_max_bitrate=None,
            video_encoder_buffer_size=None,
            use_cuda_if_possible=False,
        )
        config["output_options"]["pixel_format"] = "NV12"
    elif backend != "nvidia":
        raise ValueError(f"Unsupported WORKER_GPU: {backend}")
    return config


class Worker:
    def __init__(
        self,
        server_url,
        token,
        backend="nvidia",
        directory=Path("work"),
        poll_interval=2,
        parallel=1,
    ):
        if not server_url.startswith(("http://", "https://")):
            raise ValueError("RENDER_SERVER_URL must be an HTTP(S) URL")
        if not token:
            raise ValueError("WORKER_TOKEN must be configured")
        self.server_url = server_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "X-Worker-ID": str(uuid.uuid4()),
        }
        if backend not in ("nvidia", "amd"):
            raise ValueError(f"Unsupported WORKER_GPU: {backend}")
        self.backend = backend
        if backend == "amd":
            amd_video_quality()
        self.parallel = parse_parallel(parallel)
        self.directory = directory
        self.poll_interval = poll_interval

    async def run(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        for path in self.directory.glob("job-*"):
            if path.is_dir():
                shutil.rmtree(path)
        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=60)
        async with aiohttp.ClientSession(
            timeout=timeout, headers=self.headers
        ) as session:
            try:
                while True:
                    try:
                        if await self.run_once(session):
                            continue
                    except (aiohttp.ClientError, asyncio.TimeoutError, LeaseLost):
                        logger.exception("Server unavailable or job lease lost")
                    await asyncio.sleep(self.poll_interval)
            finally:
                with suppress(aiohttp.ClientError, asyncio.TimeoutError):
                    async with session.post(
                        f"{self.server_url}/workers/disconnect",
                        timeout=aiohttp.ClientTimeout(total=5),
                    ):
                        pass

    async def run_once(self, session):
        async with session.post(f"{self.server_url}/workers/jobs/claim") as response:
            response.raise_for_status()
            if response.status == 204:
                return False
            job = await response.json()
        logger.info("Claimed render %s", job["renderID"])
        url = f"{self.server_url}/workers/jobs/{job['renderID']}"
        headers = {"X-Lease-Token": job["leaseToken"]}
        heartbeat = asyncio.create_task(
            self._heartbeat(session, url, headers, job["leaseSeconds"])
        )

        async def execute_with_timeout():
            try:
                await asyncio.wait_for(
                    self._execute(session, url, headers, job), job["timeoutSeconds"]
                )
            except asyncio.TimeoutError:
                await self._report(
                    session,
                    url,
                    headers,
                    failure={"error": "Worker job timed out", "log": ""},
                )

        execution = asyncio.create_task(execute_with_timeout())
        finished = False
        try:
            completed, _ = await asyncio.wait(
                (heartbeat, execution), return_when=asyncio.FIRST_COMPLETED
            )
            if execution in completed:
                await execution
                finished = True
            else:
                await heartbeat
        finally:
            for task in (execution, heartbeat):
                task.cancel()
            await asyncio.gather(execution, heartbeat, return_exceptions=True)
            if not finished:
                with suppress(aiohttp.ClientError, asyncio.TimeoutError):
                    async with session.post(
                        f"{url}/release",
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=5),
                    ):
                        pass
        return True

    async def _heartbeat(self, session, url, headers, lease_seconds):
        deadline = time.monotonic() + lease_seconds
        interval = lease_seconds / 3
        while True:
            await asyncio.sleep(min(interval, max(0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                raise LeaseLost("Heartbeat deadline exceeded")
            started = time.monotonic()
            try:
                timeout = aiohttp.ClientTimeout(
                    total=min(20, max(0.1, deadline - started))
                )
                async with session.post(
                    f"{url}/heartbeat", headers=headers, timeout=timeout
                ) as response:
                    self._check_lease(response)
                    response.raise_for_status()
                deadline = started + lease_seconds
                interval = lease_seconds / 3
            except (aiohttp.ClientError, asyncio.TimeoutError):
                logger.warning("Heartbeat failed, retrying")
                interval = 1

    @staticmethod
    def _check_lease(response):
        if response.status in (404, 409):
            raise LeaseLost("Server rejected job lease")

    async def _download(self, session, url, headers, destination):
        while True:
            try:
                async with session.get(url, headers=headers) as response:
                    self._check_lease(response)
                    response.raise_for_status()
                    async with aiofiles.open(destination, "wb") as output:
                        async for chunk in response.content.iter_chunked(1024 * 1024):
                            await output.write(chunk)
                return
            except (aiohttp.ClientError, asyncio.TimeoutError):
                logger.warning("Input download failed, retrying")
                await asyncio.sleep(2)

    async def _report(self, session, url, headers, video=None, failure=None):
        while True:
            try:
                with video.open("rb") if video else nullcontext() as stream:
                    if video:
                        data = aiohttp.FormData()
                        data.add_field(
                            "video",
                            stream,
                            filename="result.mp4",
                            content_type="video/mp4",
                        )
                        request = session.post(
                            f"{url}/complete", headers=headers, data=data
                        )
                    else:
                        request = session.post(
                            f"{url}/fail", headers=headers, json=failure
                        )
                    async with request as response:
                        self._check_lease(response)
                        response.raise_for_status()
                return
            except (aiohttp.ClientError, asyncio.TimeoutError):
                logger.warning("Result delivery failed, retrying")
                await asyncio.sleep(2)

    async def _execute(self, session, url, headers, job):
        self.directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="job-", dir=self.directory
        ) as temporary:
            directory = Path(temporary)
            renderer = Renderer(directory, parallel=self.parallel)
            renderer.temp_directory.mkdir()
            renderer.output_directory.mkdir()
            replay = directory / "replay.osr"
            config_path = directory / "config.json"
            await self._download(session, f"{url}/replay", headers, replay)
            await self._download(session, f"{url}/config", headers, config_path)
            try:
                config = configure_encoder(
                    json.loads(config_path.read_text()), self.backend
                )
                config_path.write_text(json.dumps(config))
                video = await renderer.render(
                    job["renderID"],
                    str(replay),
                    str(config_path),
                    job["skin"],
                    job["customSkin"],
                )
            except Exception as error:
                logger.exception("Render %s failed", job["renderID"])
                log = format_render_error(error)
                await self._report(
                    session,
                    url,
                    headers,
                    failure={
                        "error": str(error)[:16384] or type(error).__name__,
                        "log": log[-2 * 1024 * 1024 :],
                    },
                )
            else:
                await self._report(session, url, headers, video=video)


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
    )
    worker = Worker(
        os.getenv("RENDER_SERVER_URL", "http://osubot-render-server:9732"),
        os.getenv("WORKER_TOKEN", ""),
        os.getenv("WORKER_GPU", "nvidia"),
        Path(os.getenv("WORKER_DATA_DIR", "work")).resolve(),
        parallel=os.getenv("ORV_PARALLEL", "1"),
    )

    async def run():
        task = asyncio.current_task()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
        with suppress(asyncio.CancelledError):
            await worker.run()

    asyncio.run(run())


if __name__ == "__main__":
    main()
