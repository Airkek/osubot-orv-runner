import asyncio
import logging
import os
import secrets
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

import aiofiles
from fastapi import Depends, FastAPI, File, Header, HTTPException, Response, UploadFile
from fastapi.params import Form
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import orv_config_manager
from server import RenderBroker

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("orv.server")
DATA_DIR = Path(os.getenv("RENDER_DATA_DIR", "data"))
TEMP_DIR = str(DATA_DIR / "incoming")
WORKER_TOKEN = os.getenv("WORKER_TOKEN", "")
render_manager = RenderBroker(DATA_DIR)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async def maintain():
        while True:
            try:
                render_manager.maintain()
            except Exception:
                logger.exception("Broker maintenance failed")
            await asyncio.sleep(10)

    render_manager.maintain()
    task = asyncio.create_task(maintain())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(lifespan=lifespan)


def authorize_worker(authorization: str = Header("")):
    if not WORKER_TOKEN:
        raise HTTPException(503, "WORKER_TOKEN is not configured")
    if not secrets.compare_digest(authorization, f"Bearer {WORKER_TOKEN}"):
        raise HTTPException(401, "Invalid worker token")


def lease_token(x_lease_token: str = Header(...)):
    return x_lease_token


def worker_id(x_worker_id: UUID = Header(...)):
    return str(x_worker_id)


worker_auth = [Depends(authorize_worker)]


@app.post("/workers/jobs/claim", dependencies=worker_auth)
async def claim_job(identity: str = Depends(worker_id)):
    job = render_manager.claim(identity)
    return job if job else Response(status_code=204)


@app.post("/workers/disconnect", dependencies=worker_auth)
async def disconnect_worker(identity: str = Depends(worker_id)):
    render_manager.disconnect_worker(identity)
    return {"ok": True}


@app.post("/workers/jobs/{render_id}/heartbeat", dependencies=worker_auth)
async def heartbeat(
    render_id: int,
    token: str = Depends(lease_token),
    identity: str = Depends(worker_id),
):
    render_manager.heartbeat(render_id, token, identity)
    return {"ok": True}


@app.post("/workers/jobs/{render_id}/release", dependencies=worker_auth)
async def release_job(render_id: int, token: str = Depends(lease_token)):
    render_manager.release(render_id, token)
    return {"ok": True}


@app.get("/workers/jobs/{render_id}/{kind}", dependencies=worker_auth)
async def job_input(render_id: int, kind: str, token: str = Depends(lease_token)):
    if kind not in ("replay", "config"):
        raise HTTPException(404)
    return FileResponse(render_manager.input_path(render_id, token, kind))


@app.post("/workers/jobs/{render_id}/complete", dependencies=worker_auth)
async def complete_job(
    render_id: int, video: UploadFile = File(...), token: str = Depends(lease_token)
):
    if render_manager.is_finished(render_id, token, "done"):
        return {"ok": True}
    path = render_manager.upload_path(render_id, token)
    try:
        async with aiofiles.open(path, "wb") as output:
            while chunk := await video.read(1024 * 1024):
                await output.write(chunk)
        if not path.stat().st_size:
            raise HTTPException(400, "Empty render result")
        render_manager.complete(render_id, token, path)
    finally:
        path.unlink(missing_ok=True)
    return {"ok": True}


class RenderFailure(BaseModel):
    error: str = Field(min_length=1, max_length=16384)
    log: str = Field(default="", max_length=2 * 1024 * 1024)


@app.post("/workers/jobs/{render_id}/fail", dependencies=worker_auth)
async def fail_job(
    render_id: int, failure: RenderFailure, token: str = Depends(lease_token)
):
    render_manager.fail(render_id, token, failure.error, failure.log)
    return {"ok": True}


@app.get("/available")
async def is_available():
    return "1" if render_manager.has_active_workers() else "0"


@app.post("/renders")
async def create_render(
    replayFile: UploadFile = File(...),
    resolution: str = Form("1280x720"),
    customSkin: bool = Form(False),
    skin: str = Form(None),
    useSkinHitsounds: bool = Form(True),
    useBeatmapColors: bool = Form(False),
    inGameBGDim: int = Form(75),
    loadVideo: bool = Form(True),
    loadStoryboard: bool = Form(True),
    skip: bool = Form(True),
    globalVolume: int = Form(50),
    musicVolume: int = Form(50),
    hitsoundVolume: int = Form(50),
    scrollSpeed: float = Form(26.0, ge=1.0, le=40.0),
    showScoreboard: bool = Form(False),
):
    # Save replay file
    Path(TEMP_DIR).mkdir(parents=True, exist_ok=True)
    replayUuid = uuid.uuid4()
    replay_path = Path(TEMP_DIR) / f"{replayUuid}.osr"
    config_path = Path(TEMP_DIR) / f"{replayUuid}.json"
    try:
        async with aiofiles.open(replay_path, "wb") as f:
            while chunk := await replayFile.read(1024 * 1024):
                await f.write(chunk)

        config: orv_config_manager.Config = orv_config_manager.Config()
        config.resolution = resolution
        config.fps = 60
        config.background_dim = inGameBGDim / 100
        config.use_beatmap_colors = useBeatmapColors
        config.use_beatmap_hitsounds = not useSkinHitsounds
        config.show_storyboard_or_video = loadStoryboard or loadVideo
        config.skip_intro = skip
        config.master_volume = globalVolume / 100
        config.music_volume = musicVolume / 100
        config.effects_volume = hitsoundVolume / 100
        config.scroll_speed = scrollSpeed
        config.show_leaderboard = showScoreboard

        async with aiofiles.open(config_path, "w") as f:
            content = orv_config_manager.generate_config(config)
            await f.write(content)

        # Start render process
        render_id = await render_manager.start_render(
            str(replay_path), str(config_path), skin, customSkin
        )

        return {"renderID": render_id}
    finally:
        replay_path.unlink(missing_ok=True)
        config_path.unlink(missing_ok=True)


@app.get("/status/{render_id}")
async def get_status(render_id: int):
    return render_manager.get_status(render_id)


@app.get("/renders/{render_id}")
async def get_render(render_id: int):
    path = render_manager.result_path(render_id)
    return FileResponse(path, headers={"Cache-Control": "no-store"})


class IgnoreStatusPathFilter(logging.Filter):
    def filter(self, record):
        msg = record.getMessage()
        return "/status/" not in msg


access_logger = logging.getLogger("uvicorn.access")
access_logger.addFilter(IgnoreStatusPathFilter())
