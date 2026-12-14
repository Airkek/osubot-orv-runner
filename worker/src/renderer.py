import asyncio
import logging
import os
import signal
import traceback
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Optional

import aiofiles
import aiohttp

from providers import (
    BeatmapDownloadState,
    build_beatmap_providers,
    download_with_fallback,
    order_beatmapset_providers,
)
from realm_reader import OsuLazerRealmReader
from replay_header import read_replay_hashes

# Configure logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("orv")

RENDER_OUTPUT_DIR = "renders"
TEMP_DIR = "temp"
SKIN_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10, sock_read=10)

ORV_EXEC = os.getenv("ORV_EXEC", r"/app/osu-replay-viewer/osu-replay-viewer")
USER_AGENT = (os.getenv("USER_AGENT") or "").strip() or (
    "osubot-orv-runner (+https://github.com/Airkek/osubot-orv-runner)"
)


class RenderException(Exception):
    stdout = None
    stderr = None

    def __init__(self, message, stdout=None, stderr=None):
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


def parse_parallel(value):
    try:
        count = int(value)
    except (TypeError, ValueError):
        raise ValueError("ORV_PARALLEL must be an integer from 1 to 4") from None
    if not 1 <= count <= 4:
        raise ValueError("ORV_PARALLEL must be an integer from 1 to 4")
    return count


async def run_with_timeout(cmd, timeout, env=None):
    # Start the subprocess
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        env=env,
    )

    communicate_task = asyncio.create_task(proc.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(
            asyncio.shield(communicate_task), timeout
        )
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await communicate_task
        raise
    except asyncio.TimeoutError:
        logger.warning(f"Process timed out after {timeout} seconds. Killing it.")
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            stdout, stderr = await communicate_task
        except Exception as e:
            await proc.wait()
            tb = "".join(traceback.format_exception(type(e), e, e.__traceback__))
            stdout, stderr = (
                b"failed to get stdout",
                b"failed to get stderr\n\nproc.communicate error:\n\n" + tb.encode(),
            )
        return stdout, stderr, proc, True
    else:
        return stdout, stderr, proc, False


class Renderer:
    def __init__(self, directory=Path("."), parallel=1):
        self.parallel = parse_parallel(parallel)
        self.temp_directory = directory / TEMP_DIR
        self.output_directory = directory / RENDER_OUTPUT_DIR
        self._metadata_providers, self._beatmapset_providers = build_beatmap_providers()
        self._realm_reader = OsuLazerRealmReader(ORV_EXEC)
        logger.info(
            "Beatmap providers: metadata=%s, beatmapset=%s",
            [p.name for p in self._metadata_providers],
            [p.name for p in self._beatmapset_providers],
        )

    def _get_skin_filename_key(self, skin: str, custom: bool) -> str:
        return f"custom_{skin}" if custom else skin

    async def render(
        self,
        render_id: int,
        replay_path: str,
        config_path: str,
        skin: str,
        custom_skin: bool,
    ):
        logger.info(f"Processing render {render_id}")
        # Process replay and download beatmap
        beatmap_path, download_state = await self.process_replay_file(replay_path)

        # Generate output path
        output_path = self.output_directory / f"{render_id}.mp4"

        # Build render command
        base_cmd = [
            ORV_EXEC,
            "--yes",
            "-i",
            "file",
            str(replay_path),
            "-R",
            "-O",
            str(output_path),
            "-c",
            str(config_path),
        ]
        render_env = None
        if self.parallel > 1:
            base_cmd.extend(["--parallel", str(self.parallel)])
            self.temp_directory.mkdir(parents=True, exist_ok=True)
            # Keep ORV segment files inside the job for cleanup after cancellation
            render_env = {**os.environ, "TMPDIR": str(self.temp_directory.resolve())}

        skin_filename_key = None
        skin_id = None
        if skin:
            logger.info(f"Using skin: {skin} (custom={custom_skin})")
            skin_filename_key = self._get_skin_filename_key(skin, custom_skin)
            skin_id = await self._realm_reader.find_skin_id(skin_filename_key)
            if skin_id:
                base_cmd.extend(["-s", "id", str(skin_id)])
            else:
                skin_path = await self.download_skin(skin, custom_skin)
                base_cmd.extend(["-s", "import", str(skin_path)])

        attempt = 0
        stdout = b""
        stderr = b""
        proc = None
        timed_out = False

        while True:
            attempt += 1
            cmd = list(base_cmd)
            if beatmap_path:
                cmd.extend(["-osz", str(beatmap_path)])

            logger.info(
                "Starting render for %s (attempt=%s beatmapset_provider=%s parallel=%s)",
                render_id,
                attempt,
                download_state.current_provider
                if download_state is not None
                else "none",
                self.parallel,
            )
            stdout, stderr, proc, timed_out = await run_with_timeout(
                cmd, timeout=900, env=render_env
            )

            for stream in (stdout or b"", stderr or b""):
                for line in stream.decode(errors="replace").splitlines():
                    if line.startswith(("[VA-API]", "[Parallel]")):
                        logger.info("Render %s: %s", render_id, line)

            if timed_out:
                raise RenderException(
                    "Renderer killed due to 15min timeout", stdout, stderr
                )

            stderr_text = stderr.decode(errors="ignore") if stderr else ""
            for line in stderr_text.splitlines():
                if line.startswith("[Replay] "):
                    message = line.removeprefix("[Replay] ").strip()
                    if message:
                        raise RenderException(
                            f"Renderer error: {message}", stdout, stderr
                        )

            if (
                "Beatmap not found" in stderr_text
                and beatmap_path
                and download_state is not None
            ):
                # Clean up old .osz and retry with next provider(s)
                try:
                    if Path(beatmap_path).exists():
                        Path(beatmap_path).unlink()
                except Exception:
                    pass

                logger.warning(
                    "Beatmap not found in downloaded beatmapset_id=%s; excluding tried providers %s",
                    download_state.metadata.beatmapset_id,
                    sorted(download_state.attempted),
                )
                try:
                    beatmap_path = await self._download_beatmapset_with_fallback(
                        download_state
                    )
                except RenderException as error:
                    raise RenderException(str(error), stdout, stderr) from error
                continue

            break

        if "Beatmap not found" in (stderr.decode(errors="ignore") if stderr else ""):
            raise RenderException(
                "Renderer error: Beatmap not found in beatmapset.", stdout, stderr
            )
        elif (
            proc.returncode != 0
            or not output_path.exists()
            or output_path.stat().st_size == 0
        ):
            raise RenderException("Unknown renderer error", stdout, stderr)

        # Notify success
        logger.info(f"Render {render_id} finished successfully")
        return output_path

    async def download_skin(self, skin: str, custom: bool) -> Path:
        if custom:
            url = f"https://link.issou.best/skin/clientdownload/{skin}"
            filename = f"custom_{skin}.osk"
        else:
            url = f"https://dl.issou.best/ordr/skins/{skin}.osk"
            filename = f"{skin}.osk"

        path = (
            self.temp_directory / filename
        )  # use real skin name to store it in the game

        if path.exists():
            path.unlink()

        logger.info(f"Downloading skin: {filename} from {url}")
        await self._download_skin_archive(url, path)
        logger.info("Skin saved: %s (%s bytes)", filename, path.stat().st_size)
        return path

    async def _download_skin_archive(self, url: str, path: Path):
        partial = path.with_name(path.name + ".part")
        async with aiohttp.ClientSession(
            timeout=SKIN_DOWNLOAD_TIMEOUT, headers={"User-Agent": USER_AGENT}
        ) as session:
            for attempt in range(2):
                try:
                    async with session.get(url) as response:
                        if response.status == 404:
                            raise RenderException("This skin does not exist")
                        if response.status >= 500 or response.status == 429:
                            response.raise_for_status()
                        if response.status != 200:
                            raise RenderException(
                                f"Skin download failed: HTTP {response.status}"
                            )
                        try:
                            prefix = await response.content.readexactly(4)
                        except asyncio.IncompleteReadError as error:
                            raise RenderException(
                                "Skin download returned an invalid archive"
                            ) from error
                        if prefix != b"PK\x03\x04":
                            raise RenderException(
                                "Skin download returned an invalid archive"
                            )
                        async with aiofiles.open(partial, "wb") as output:
                            await output.write(prefix)
                            async for chunk in response.content.iter_chunked(
                                1024 * 1024
                            ):
                                await output.write(chunk)
                    partial.replace(path)
                    return
                except (TimeoutError, aiohttp.ClientError) as error:
                    if attempt == 1:
                        reason = (
                            "timed out" if isinstance(error, TimeoutError) else "failed"
                        )
                        raise RenderException(
                            f"Skin download {reason} after 2 attempts; try again or choose another skin"
                        ) from error
                    logger.warning(
                        "Skin download interrupted, retrying: %s", type(error).__name__
                    )
                finally:
                    partial.unlink(missing_ok=True)

    async def _download_beatmapset_with_fallback(
        self, state: BeatmapDownloadState
    ) -> Path:
        beatmap_path = self.temp_directory / f"{uuid.uuid4()}.osz"

        timeout = aiohttp.ClientTimeout(total=40, connect=10, sock_read=40)
        headers = {"User-Agent": USER_AGENT}

        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            if await download_with_fallback(session, state, beatmap_path):
                return beatmap_path

        raise RenderException("Failed to download beatmapset from all providers")

    async def process_replay_file(
        self, replay_path: str
    ) -> tuple[Optional[Path], Optional[BeatmapDownloadState]]:
        logger.info(f"Parsing replay: {replay_path}")
        try:
            replay = read_replay_hashes(replay_path)
            logger.info(f"Replay hash: {replay.replay_hash}")
            logger.info(f"Beatmap hash: {replay.beatmap_hash}")
        except Exception as e:
            logger.error(f"Failed to parse replay: {e}")
            raise e

        imported = await self._realm_reader.has_beatmap(replay.beatmap_hash)
        if imported:
            logger.info(
                f"Beatmap hash found in osu!lazer Realm, skipping download: {replay.beatmap_hash}"
            )
            return None, None

        beatmapset_id: Optional[int] = None

        timeout = aiohttp.ClientTimeout(total=20, connect=10, sock_read=20)
        headers = {"User-Agent": USER_AGENT}

        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            for provider in self._metadata_providers:
                logger.info(f"Trying metadata provider: {provider.name}")
                try:
                    res = await provider.lookup_by_md5(session, replay.beatmap_hash)
                    if not res:
                        continue
                    beatmapset_id = res.beatmapset_id
                    logger.info(
                        "Resolved md5 via %s: beatmapset_id=%s beatmap_id=%s",
                        res.provider or provider.name,
                        res.beatmapset_id,
                        res.beatmap_id,
                    )
                    break
                except Exception as e:
                    logger.error(f"Error getting metadata from {provider.name}: {e}")
                    continue

            if not beatmapset_id:
                raise RenderException(
                    "Could not get beatmap info from metadata providers"
                )

        beatmapset_providers = order_beatmapset_providers(
            self._beatmapset_providers, res
        )
        logger.info(
            "Download order for beatmapset %s (status=%s video=%s): %s",
            beatmapset_id,
            res.status,
            res.has_video,
            [provider.name for provider in beatmapset_providers],
        )
        state = BeatmapDownloadState(res, beatmapset_providers)
        beatmap_path = await self._download_beatmapset_with_fallback(state)
        return beatmap_path, state


def format_render_error(error):
    log = "".join(traceback.format_exception(error))
    if isinstance(error, RenderException):
        log += "\n\n=====================STDOUT=====================\n\n"
        log += (error.stdout or b"(empty)\n").decode(errors="replace")
        log += "\n\n=====================STDERR=====================\n\n"
        log += (error.stderr or b"(empty)\n").decode(errors="replace")
    return log
