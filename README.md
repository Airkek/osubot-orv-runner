# osubot-render-server / osubot-orv-worker

The server provides the existing osu! replay rendering API and a persistent job broker.
Workers connect to it over HTTP, download jobs, render with
[osu-replay-viewer-continued](https://github.com/Airkek/osu-replay-viewer-continued),
and upload videos or failure diagnostics. Workers need no incoming ports or shared storage.
The API remains compatible with [osubot-telegram](https://github.com/Airkek/osubot-telegram).

## Project layout

`server/` and `worker/` are independent projects. Each has its own `src/`,
Dockerfile, Compose configuration, dependencies, environment example, and tests.
Each Docker build uses only its own project directory as context. Either directory
can be copied to another machine and built without the other project.
The repository-level `tests/` contains HTTP integration tests that use both projects.

```text
server/
  src/
  tests/
  Dockerfile
  compose.yml
  requirements.txt
  .env.example
worker/
  src/
  docker/
  tests/
  Dockerfile
  compose.yml
  compose.amd.yml
  requirements.txt
  .env.example
```

## Quick Start

### Server

From `server/`, copy `.env.example` to `.env` and set `WORKER_TOKEN` to a random
secret (`openssl rand -hex 32`):

```bash
cd server
cp .env.example .env
# Set WORKER_TOKEN in .env
docker compose up -d --build
```

This starts only `osubot-render-server`. The API is published on port 9732.
The server has no GPU, FFmpeg, Weston, viewer, or osu! account requirements.

### NVIDIA worker

In a separate shell, from `worker/`, create its own `.env`. Set `WORKER_TOKEN`
to the same secret as the server, and set `RENDER_SERVER_URL` to the server URL:

```bash
cd worker
cp .env.example .env
# Set WORKER_TOKEN and RENDER_SERVER_URL in .env
docker compose up -d --build
```

This starts only `osubot-orv-worker`, with its own Compose project and container.
For a server on the same PC, use `http://host.docker.internal:9732`; both worker
Compose files map this hostname to the Docker host. For another PC, use the main
server's reachable IP address or hostname, for example `http://192.168.1.10:9732`.
The projects communicate over HTTP and do not need a shared Docker network.

### AMD worker on a second Linux PC

Copy only `worker/` to the second PC. Create `.env` there and set:

```dotenv
WORKER_TOKEN=<same secret as the main server>
RENDER_SERVER_URL=http://192.168.1.10:9732
ORV_DATA_DIR=./orv-data
VAAPI_DEVICE=/dev/dri/renderD128
AMD_VIDEO_QUALITY=26
ORV_PARALLEL=2
```

From that worker directory, start the AMD variant:

```bash
docker compose -f compose.amd.yml up -d --build
```

`compose.amd.yml` is standalone; do not merge it with `compose.yml`. It launches
one AMD worker container and does not start another server. Ryzen AI Max+ 395 uses
Mesa OpenGL for rendering and VA-API H.264 for encoding. The host needs a recent
Linux kernel, AMD firmware, and working `/dev/dri` support for the integrated GPU.
Choose the appropriate render node when there are multiple GPUs. No ROCm or CUDA
installation is required for this worker. Startup rejects software OpenGL and
runs a small VA-API encode to check actual device access before accepting jobs.

Use a separate `ORV_DATA_DIR` for each worker; the viewer's writable Realm database
must not be shared by multiple running viewers. Keep the server and all workers
on the same runner version. For communication across an untrusted network, use
HTTPS through a reverse proxy or a private VPN. The shared worker token protects
the worker endpoints; the existing public render API remains unauthenticated.

### Viewer and display

Worker images download the latest stable Linux x64 `Release` viewer by default.
The current stable release is ORV `v0.12.0`.
The archive is self-contained; the image includes ICU and needs no separate .NET
installation. To fetch a newer viewer, rebuild the worker with `--no-cache`.
Select a pre-release with `--build-arg OSU_VIEWER_VERSION=<tag>`.
Use the same Compose `-f` option for rebuilding a remote AMD worker.

Each worker starts its own headless Weston compositor and uses native Wayland.
No display server, monitor, Xauthority, privileged mode, or host IPC is needed.
The NVIDIA variant requires NVIDIA Container Toolkit and a compatible host driver;
the AMD variant uses Mesa. Both mount `/dev/dri`. `WESTON_WIDTH` and `WESTON_HEIGHT`
set the virtual display size (default 1920x1080); render resolution remains per job.
A compositor failure stops the container so its active job can be recovered.

The viewer uses `client_52.realm` and migrates `client_51.realm` on first startup.
Automatic read-only database discovery supports both names. Update an explicit
`OSU_LAZER_REALM_PATH` after migration.

## Recovery and job lifecycle

- Jobs, input files, results, and diagnostics live under `RENDER_DATA_DIR` on the
  server. SQLite preserves the queue, IDs, active leases, and completed results
  across server/container restarts. Keep that directory when recreating the server
- A worker takes one job at a time and renews its lease every third of the lease
  interval, including during downloads and uploads. Multiple workers claim jobs atomically
- `ORV_PARALLEL` controls ORV processes within one replay, independently of the job
  queue. The native viewer verifies and muxes the segments, with sequential fallback
  if playback diverges. Set `ORV_PARALLEL=2` on faex1; the default is `1`
- If a worker crashes, loses power, or loses connectivity for longer than its lease,
  the broker requeues the job. The default lease is 120 seconds; expiry is checked
  every 10 seconds and whenever a job is claimed or a public status is requested
- Each attempt has a unique lease token. A previous worker cannot renew, fail, or
  overwrite a job after its lease expires or another worker receives the job
- Delivery is at least once: a job can be rendered again after a lost worker.
  Completion and failure reports are idempotent for the accepted attempt. A lost
  response after acceptance does not replace the accepted video or requeue the job
- Transient connection failures retry while the lease remains valid. If the worker
  cannot renew its lease, it cancels rendering and discards its local files. After
  connectivity returns, it polls again. A server restart preserves still-valid leases
- `SIGTERM`/Ctrl+C cancels the renderer and its FFmpeg process group, then releases
  the job immediately when the server is reachable. Otherwise lease expiry recovers it
- A server-enforced 30-minute attempt deadline also applies when heartbeats continue.
  After three interrupted/expired attempts, the job fails instead of looping forever.
  An explicit renderer error is final immediately and retains its message in public status
- The server serves only a completely received result. Partial uploads cannot be
  downloaded. Successful videos and their job records expire 15 minutes after completion
- Failed replays and logs remain under `data/failed_replays/<renderID>/`. Clean them
  periodically according to your storage policy. Temporary worker files are removed
  after each job; crash leftovers are removed when that worker next starts

The public API keeps `POST /renders`, `GET /status/{id}`, `GET /renders/{id}`, and
`GET /available`, including the existing `render\nin queue`, `render`, `done`, and
`fail\n<reason>` statuses. With no workers connected, jobs stay queued.
`GET /available` returns the JSON string `"1"` only when at least one worker has
polled for a job or sent a valid job heartbeat within `JOB_LEASE_SECONDS`; otherwise
it returns `"0"`. Busy workers count as active. Each process has a unique worker ID.
Graceful shutdown unregisters that worker immediately when the server is reachable;
a crash or network outage is detected when its last activity expires (120 seconds
by default). The worker registry persists across server restarts and expired entries
never make the endpoint available. The string response format is retained for bot
compatibility.

Old `./renders` and `./failed_replays` mounts are replaced by `RENDER_DATA_DIR`.
Old in-memory queued jobs cannot be migrated; drain them before replacing the old service.
The worker's existing `ORV_DATA_DIR` can be reused without copying it to the server.
After moving into project directories, use absolute paths or adjust relative paths
to reuse the existing server data and worker viewer database.

## Configuration

Server settings belong in `server/.env`; worker settings belong in `worker/.env`.
Relative volume paths are resolved within the corresponding project directory.

| Variable | Used by | Default |
|----------|---------|---------|
| `WORKER_TOKEN` | Server and workers, required shared secret | unset |
| `RENDER_DATA_DIR` | Server persistent storage | `./data` |
| `RENDER_SERVER_PORT` | Server published port | `9732` |
| `RENDER_SERVER_URL` | Remote worker's server URL | set explicitly |
| `JOB_LEASE_SECONDS` | Server lease duration, minimum 3 | `120` |
| `JOB_MAX_ATTEMPTS` | Server interrupted-attempt limit | `3` |
| `JOB_TIMEOUT_SECONDS` | Server maximum duration per attempt | `1800` |
| `OSU_VIEWER_VERSION` | Worker viewer release used at build time | `latest` |
| `ORV_PARALLEL` | ORV video processes per replay, 1–4; set `2` on faex1 | `1` |
| `ORV_DATA_DIR` | Each worker's viewer database and cache | `./orv-data` |
| `VAAPI_DEVICE` | AMD worker's render node | `/dev/dri/renderD128` |
| `AMD_VIDEO_QUALITY` | AMD worker's H.264 constant QP (1–51, lower means higher quality) | `26` |
| `OSU_API_CLIENT_ID` | Workers' osu! API v2 OAuth Client ID | unset |
| `OSU_API_CLIENT_SECRET` | Workers' osu! API v2 OAuth Client Secret | unset |

Register an [osu! OAuth application](https://osu.ppy.sh/home/account/edit#new-oauth-application)
and put its credentials in each worker's `.env`. Only workers contact osu! APIs and
mirrors. The viewer subprocess inherits these credentials; they are not written into
job configs or accepted from render requests. The runner and viewer obtain their own
API v2 access tokens automatically. Without credentials or when the official lookup
fails, metadata lookup falls back to mirrors. `OSU_API_V1_KEY` is no longer used.

Metadata mirrors are tried in order: Nerinyan, osu.direct, Mino, then
[Hinamizawa](https://mirror.hinamizawa.ai/docs). The default beatmapset download order is osu.direct,
Nerinyan, osu!gatari, Mino, [Nekoha](https://mirror.nekoha.moe/),
[BeatConnect](https://beatconnect.io/), [Sayobot](https://osu.sayobot.cn/), [osu!dl](https://osudl.org/),
[o!rdr cache](https://ordr.issou.best/docs/), [Mirria](https://mirror.lisek.cc/docs), then Hinamizawa.

Download layers are adapted from the MD5 lookup response:

| Metadata | First download sources |
|----------|------------------------|
| Ranked | o!rdr cache, then osu.direct, then Nekoha |
| Approved, loved | osu.direct, then Nekoha |
| Graveyard, pending, WIP | Nekoha, then osu.direct |
| Has video | Mirria, then o!rdr cache, then the status-specific order (without repeating o!rdr) |
| Missing or unrecognised status | Probe the ordinary mirrors together |

Each priority source above is a separate layer. osu.direct is attempted directly
for ranked, approved, and loved sets; other priority sources are probed first.
The remaining ordinary mirrors are probed concurrently, and the first to return
ZIP bytes is selected for a full download. Pending probes are cancelled and drained
before downloading. A probe requests `Range: bytes=0-3`, accepts HTTP 200 or 206,
and reads only four bytes, with a 6-second total timeout (3 seconds for connection
and socket reads). Servers that ignore Range are supported; HTML error pages are
rejected even with HTTP 200. Full downloads also reject non-ZIP responses.

Hinamizawa aggregates other mirrors and is always attempted last, without probing.
Status and video flags are optional; no extra metadata
requests are made to fill missing fields. Each replay keeps its own provider order,
including retries when the renderer reports `Beatmap not found`. A replay also keeps
its own set of attempted providers: failed probes and every started full download
are excluded from subsequent attempts. Cancelled probes and successful probes whose
provider has not downloaded yet remain candidates. Retries search all remaining
providers, including those earlier in the list than the previous winner; retrying
a replay as a new render starts with a fresh set. Exclusions apply to the configured
providers; upstream choices inside an aggregator are controlled by that service.
Maps already in the local Realm still skip lookup and download.

Hinamizawa uses `/api/v2/md5/{md5}` for
metadata and `/api/v1/hinai/d/{id}` for `.osz` bytes, since its plain `/d/{id}` returns
JSON by default. No additional credentials are needed. Requests identify the runner
with a descriptive `User-Agent`; set `USER_AGENT` to override it.
Nekoha uses `/api/download/{id}` for `.osz` bytes. Its documented API has no MD5
lookup, so it is registered only as a download provider.
Sayobot uses `/beatmaps/download/full/{id}` on `txy1.sayobot.cn`; osu!dl uses
`/s/{id}`. Both are download providers without additional credentials, and their
redirects are followed automatically. osu!dl mirrors ranked, approved, and loved
sets; some copyright-restricted archives omit audio and image assets.
Mirria uses `/d/{id}` and includes video by default.
BeatConnect uses the direct `/b/{id}` archive download without API credentials;
it is registered only as a download provider.
o!rdr uses `https://dl2.issou.best/ordr/maps/{id}.osz` without credentials. This is
its render cache, not a complete beatmap mirror: missing sets fall through to other
providers. It is probed first for ranked sets without video, and after Mirria for
any set with video; otherwise
it participates in the ordinary parallel probe group. The cache does not guarantee
that every archive contains video.

### Render settings added in v0.11.0-pre

`POST /renders` accepts the optional multipart field `showScoreboard` (default `false`),
matching the name and default in the [o!rdr API](https://ordr.issou.best/docs/).
It maps to the viewer's `game_settings.show_leaderboard`.

```bash
curl -X POST http://localhost:9732/renders \
  -F replayFile=@replay.osr \
  -F showScoreboard=true
```

The scoreboard needs API v2 credentials. If credentials are missing or the API is unavailable,
the viewer continues rendering without it. Existing clients can omit this field.

The runner implements a subset of o!rdr render settings. Matching options use o!rdr's field
names where supported by the viewer; this does not imply full o!rdr API compatibility.

### Local encoder settings

NVIDIA encoder defaults are managed in `server/src/orv_config_manager.py`, independently of render
requests. The AMD worker uses ORV 0.12.0 native `Vaapi` mode, NV12, and `h264_vaapi`
with CQP 26 (`AMD_VIDEO_QUALITY`, range 1–51). Frames pass from OpenGL through
DMA-BUF to VA-API without the former external FFmpeg video wrapper. Native encoding
requires FFmpeg 8 shared libraries, included in the worker image. No target video
bitrate is set in this mode:


| Constant | Viewer config under `ffmpeg_options` | Default |
|----------|--------------------------------------|---------|
| `FFMPEG_RATE_CONTROL` | `video_rate_control` | `"ConstantQuantizer"` |
| `FFMPEG_QUALITY` | `video_quality` | `26` |
| `FFMPEG_BITRATE` | `video_encoder_bitrate` | `"100M"` |
| `FFMPEG_MAX_BITRATE` | `video_encoder_max_bitrate` | `None` |
| `FFMPEG_BUFFER_SIZE` | `video_encoder_buffer_size` | `None` |
| `FFMPEG_GOP_SIZE` | `video_encoder_gop_size` | `450` |
| `FFMPEG_AUDIO_BITRATE` | `audio_encoder_bitrate` | `160000` |

`FFMPEG_RATE_CONTROL` accepts `"ConstantQuantizer"`, `"ConstantQuality"`, `"VariableBitrate"`,
and `"ConstantBitrate"`. The runner uses `h264_nvenc` with preset `p7` and CQP 26,
matching o!rdr's regular NVENC settings. Lower quality values mean higher quality (0–51).
Do not combine quality with VBR/CBR, or bitrate limits with CQP; the viewer rejects incompatible
settings. For 20 Mbit/s VBR, set `FFMPEG_RATE_CONTROL = "VariableBitrate"`, `FFMPEG_QUALITY = None`,
`FFMPEG_BITRATE = "20M"`, `FFMPEG_MAX_BITRATE = "30M"`, and `FFMPEG_BUFFER_SIZE = "40M"`.

GOP size is a positive frame count, or `None` to keep the encoder default. Audio bitrate is
an integer in bits per second. These two fields require a viewer release that includes their
support; older releases ignore them. To match o!rdr's regular NVENC settings, use
`FFMPEG_RATE_CONTROL = "ConstantQuantizer"`, `FFMPEG_QUALITY = 26`,
`FFMPEG_GOP_SIZE = 450`, and `FFMPEG_AUDIO_BITRATE = 160000`, keeping preset `p7`.

### Tests

```bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -s server/tests -v
python -m unittest discover -s worker/tests -v
python -m unittest discover -s tests -v
```

## Requirements

Workers use Ubuntu 26.04, the distribution's FFmpeg package, and Python in a virtual
environment. The NVIDIA variant uses CUDA 13.4.3; the host driver must support that
image and FFmpeg's NVENC API. The AMD variant uses Mesa and VA-API. The lightweight
server uses Python 3.14 slim. Docker and Docker Compose are required.

Note: this repository is provided for reference and experimentation only.

**Warning — Not Production Ready**

Do not use this project "as is" in production or expose it to untrusted users.
Below are the main reasons and risks to consider:

- **Hardcoded configuration and behavior**: Many values (paths, ports,
	timeouts, or feature flags) are hardcoded. That makes the service brittle
	and difficult to adapt securely to different environments.
- **Public API access control**: The worker API requires a shared token, but
	the public render API has no authentication or rate limiting. Exposing it
	can allow unauthorized use or abuse.
- **Insufficient input validation and sanitization**: Replay files, user
	input, or query parameters are not fully validated. Malformed or malicious
	inputs may crash the service or enable security issues.
- **Missing production-grade error handling and logging**: Errors may leak
	sensitive information or fail silently; there is no structured logging,
	monitoring, or alerting configured.
- **Dependencies and maintenance**: Third-party libraries used by the
	project may be outdated or have known vulnerabilities. The project may
	not be actively maintained or patched for security issues.

Recommended actions if you want to build on this project:

- Use it only for local testing or as a reference implementation.
- Conduct a security and code audit before deploying.
- Add authentication, authorization, and rate limiting.
- Replace hardcoded settings with a configurable system (env vars,
	configuration files) and document defaults.
- Add input validation, structured logging, and monitoring.
- Run the service in an isolated environment (container, VM) with
	resource limits and a reverse proxy in front.
- Keep dependencies up to date and run vulnerability scans.

For now, treat this repository as a learning or prototyping resource,
not as a ready-to-use production service.

## License

This project is licensed under the GNU General Public License v3.0 - see the [LICENSE](LICENSE) file for details.
