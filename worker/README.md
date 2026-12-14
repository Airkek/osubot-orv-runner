# osubot-orv-worker

Standalone polling renderer. This directory is the complete Docker build context;
no files from the server project are needed to build or run the worker.

## Configure

```bash
cp .env.example .env
```

Set `WORKER_TOKEN` to the same secret as the server. Set `RENDER_SERVER_URL`:

- Server on the same PC: `http://host.docker.internal:9732`
- Server on another PC: its reachable IP/hostname, e.g. `http://192.168.1.10:9732`

Both Compose files map `host.docker.internal` to the Docker host. The worker uses
outgoing HTTP requests; no incoming ports or shared Docker network are needed.
Keep a separate `ORV_DATA_DIR` for every worker. To reuse an existing viewer
cache/database, set this variable to its absolute path.

Idle job polling and busy job heartbeats keep this process visible to the server's
`/available` endpoint. Each process uses a unique worker ID. On graceful shutdown,
the worker unregisters after cancelling and releasing any current job; after a
crash, the server expires its presence using the job lease timeout.

## GPU backend

The same worker code supports both backends. `WORKER_GPU=nvidia` uses the API's
NVENC configuration; `WORKER_GPU=amd` applies native VA-API settings. It defaults
to `nvidia` for direct Python/image launches. Set it explicitly in `.env` for
Podman or direct launches. The Compose files select the matching image and runtime
backend themselves, so the AMD profile cannot accidentally override a NVIDIA worker.

| Hardware | Compose file | Encoding |
|----------|--------------|----------|
| NVIDIA | `compose.yml` | `h264_nvenc`, NVENC |
| AMD | `compose.amd.yml` | `h264_vaapi`, native VA-API |

## NVIDIA

Requires NVIDIA Container Toolkit, a compatible NVIDIA driver, and `/dev/dri`.

```bash
docker compose up -d --build
```

## AMD on Linux

Requires ORV 0.12.0 or newer and uses its native zero-copy VA-API encoder
(OpenGL → DMA-BUF → H.264), with FFmpeg 8 shared libraries included in the image. Ryzen AI Max+ 395 needs a recent kernel and AMD
firmware. Set `VAAPI_DEVICE` if the GPU uses a different render node, and optionally
adjust `AMD_VIDEO_QUALITY` (H.264 constant QP, default `26`, range 1–51). Lower values
increase quality and file size. The encoder uses CQP rather than a fixed target
bitrate, so simple scenes can produce smaller files. Existing `AMD_VIDEO_BITRATE`
settings can be removed. Startup verifies hardware rendering and VA-API CQP
encoding before claiming jobs.

```bash
docker compose -f compose.amd.yml up -d --build
```

Choose one Compose file; each is standalone and runs only the worker container.
The server is started separately from its own project directory.

## Parallel recording

Set `ORV_PARALLEL=1`, `2`, `3`, or `4` in the worker's `.env` (default `1`).
For faex1, use `ORV_PARALLEL=2`. This passes `--parallel 2` to ORV and splits
one replay across two video processes; it does not claim two server jobs.
The worker still downloads, reports, and renews a single job lease. ORV handles
segment checks, audio, and the final MP4 mux, and can retry sequentially if playback
diverges at a segment boundary. VA-API and parallel diagnostics appear in worker logs.
Temporary segments stay within the job directory and are cleaned up after completion,
cancellation, or lease loss. Worker shutdown terminates the complete process group.

## Rootless Podman autostart

`deploy/osubot-orv-worker.container` is a user systemd Quadlet for the AMD image.
Its default paths assume this project is at `~/projects/osubot-orv-runner/worker`;
adjust `EnvironmentFile` and `Volume` if it is elsewhere. The `keep-groups` option
retains the user's permission to access the GPU render device with the crun runtime.

```bash
podman build --build-arg WORKER_GPU=amd -t localhost/osubot-orv-worker:amd .
mkdir -p orv-data ~/.config/containers/systemd
cp deploy/osubot-orv-worker.container ~/.config/containers/systemd/
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user start osubot-orv-worker.service
```

The Quadlet starts on boot and restarts a failed worker. Server connectivity is
retried automatically. Use `journalctl --user -u osubot-orv-worker.service` for logs.

Skin downloads allow at most two attempts, each capped at 30 seconds with a
10-second read timeout. A stalled download is retried, partial files are removed,
and a clear skin download error is returned if both attempts fail.

## Viewer updates

The default image uses the latest stable ORV release (`latest`, currently 0.12.0).
Set `OSU_VIEWER_VERSION` in `.env` to pin a specific tag. Rebuild with `--no-cache`
to fetch a newer release when using `latest`. Native VA-API and `ORV_PARALLEL`
require ORV 0.12.0 or newer.
Keep `-f compose.amd.yml` when rebuilding or managing the AMD variant.

## Tests

```bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
```
