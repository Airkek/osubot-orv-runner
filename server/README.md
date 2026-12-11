# osubot-render-server

Standalone API and SQLite job broker. This directory is the complete Docker build
context; the worker project is not needed to build or run the server.

## Run

```bash
cp .env.example .env
# Set WORKER_TOKEN to a secret generated with: openssl rand -hex 32
docker compose up -d --build
```

The API is available on port 9732 by default. Jobs and results persist under
`RENDER_DATA_DIR` (`./data` by default). Use the same `WORKER_TOKEN` on all workers.
Server settings live in this directory's `.env`. Existing data can be reused by
setting `RENDER_DATA_DIR` to its absolute path.

The server never starts a worker. Workers connect to its published HTTP address
and do not need to join its Docker network.

Host-specific networks and DNS aliases belong in a local `compose.override.yml`
beside `compose.yml`. Compose loads it automatically and Git ignores it. An alias
for the old `osu-replay-viewer-server` name can preserve an existing bot URL without
recreating the bot container.

`GET /available` returns the JSON string `"1"` when at least one idle or busy
worker is active, otherwise `"0"`. Worker polls and valid job heartbeats renew
activity for `JOB_LEASE_SECONDS` (default 120 seconds). Graceful worker shutdown
unregisters it immediately; crashes are detected by expiration.

## Tests

```bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
```
