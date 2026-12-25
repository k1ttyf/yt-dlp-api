# yt-dlp REST API

[![CI](https://github.com/k1ttyf/yt-dlp-api/actions/workflows/ci.yml/badge.svg)](https://github.com/k1ttyf/yt-dlp-api/actions/workflows/ci.yml)
[![Coverage](https://img.shields.io/badge/coverage-94%25-brightgreen)](https://github.com/k1ttyf/yt-dlp-api/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11+-blue)](https://github.com/k1ttyf/yt-dlp-api/blob/main/pyproject.toml)
[![License: MIT](https://img.shields.io/github/license/k1ttyf/yt-dlp-api)](LICENSE)

FastAPI service for downloading videos, pulling metadata and engagement counts, and extracting transcripts with [yt-dlp](https://github.com/yt-dlp/yt-dlp).

## What it does

- `GET /api/v1/jobs/{job_id}/file` streams finished files over HTTP. Video downloads default to H.264 + AAC in an MP4 container with `+faststart`, so files play without re-encoding in Telegram, iOS, QuickTime, and browsers.
- Requests for the same video and format issue a new `job_id` while reusing cached files on disk (kept for 1 hour, refreshed on each hit) or linking to an active download instead of starting a second `yt-dlp` process.
- `POST /api/v1/cancel` and `POST /api/v1/jobs/{job_id}/cancel` drop queued jobs or stop a running `yt-dlp` subprocess (`SIGTERM`, then `SIGKILL`).
- `GET /api/v1/info` returns video metadata along with view, like, comment, and subscriber counts (plus optional formats and subtitles). `GET /api/v1/transcript` returns subtitles or auto-captions as JSON, plain text, SRT, or VTT without downloading media.
- Optional HMAC-signed webhooks notify your service on `job.completed`, `job.failed`, and `job.cancelled` (including cache hits), restricted to an explicit host allowlist.
- For datacenter IPs, the stack pairs `curl-cffi` TLS impersonation, Node.js 22 with `yt-dlp-ejs`, and a `bgutil-ytdlp-pot-provider` sidecar for Proof-of-Origin (PO) tokens. Each run uses a temporary copy of the cookie file, and container health checks hit `/liveness` so they don't burn YouTube sessions.

## Quick start

### Docker Compose (recommended)

```bash
git clone https://github.com/k1ttyf/yt-dlp-api.git
cd yt-dlp-api

mkdir -p downloads cookies logs

cat > .env << 'EOF'
API_KEY=["your-secure-api-key"]
ALLOW_DEGRADED_START=true
EOF

# Place your exported YouTube cookies in ./cookies/youtube.txt (see Cookie setup below)
sudo chown -R 1000:1000 ./cookies ./downloads ./logs

docker compose up -d --build
curl http://localhost:8000/liveness
```

This starts three containers:
- `ytdlp-api`: the FastAPI service (port `8000`, metrics on `9090`).
- `bgutil-provider`: local PO token generator (`brainicism/bgutil-ytdlp-pot-provider`) used by `yt-dlp` on datacenter IPs.
- `autoheal`: restarts `ytdlp-api` if its `/liveness` probe fails.

### Local development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

## API usage

All API endpoints (except `/health`, `/liveness`, `/readiness`, `/docs`, `/redoc`, and `/metrics`) require the `X-API-Key` header.

### Video info

```bash
# Full metadata (includes view_count, like_count, comment_count, channel_follower_count)
curl -H "X-API-Key: your-api-key" \
  "http://localhost:8000/api/v1/info?url=https://www.youtube.com/watch?v=dQw4w9WgXcQ"
```

### List formats

```bash
curl -H "X-API-Key: your-api-key" \
  "http://localhost:8000/api/v1/formats?url=https://www.youtube.com/watch?v=dQw4w9WgXcQ"
```

### Get a transcript (no media download)

```bash
# Timed JSON segments + flattened text
curl -H "X-API-Key: your-api-key" \
  "http://localhost:8000/api/v1/transcript?url=https://www.youtube.com/watch?v=dQw4w9WgXcQ&lang=en"

# Plain text (ready for LLM prompts)
curl -H "X-API-Key: your-api-key" \
  "http://localhost:8000/api/v1/transcript?url=https://www.youtube.com/watch?v=dQw4w9WgXcQ&fmt=text"

# SRT or raw VTT
curl -H "X-API-Key: your-api-key" \
  "http://localhost:8000/api/v1/transcript?url=https://www.youtube.com/watch?v=dQw4w9WgXcQ&fmt=srt"
```

Parameters: `lang` (default `en`), `source` (`manual`, `auto`, or `any`), `fmt` (`json`, `text`, `srt`, `vtt`).

### Start a download, check status, and fetch the file

```bash
# 1. Queue an async video download (or pass "extract_audio": true, "audio_format": "mp3")
curl -X POST http://localhost:8000/api/v1/download \
  -H "X-API-Key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "format_id": "best"
  }'
# → 202 {"job_id": "550e8400-e29b-41d4-a716-446655440000", "status": "pending", ...}

# 2. Check job progress / status
curl -H "X-API-Key: your-api-key" \
  http://localhost:8000/api/v1/jobs/550e8400-e29b-41d4-a716-446655440000

# 3. Download the finished file over HTTP once status is "completed"
curl -H "X-API-Key: your-api-key" -OJ \
  http://localhost:8000/api/v1/jobs/550e8400-e29b-41d4-a716-446655440000/file
```

### Cancel a queued or running download

Both endpoints remove queued jobs (`pending` or `retrying`) and stop active downloads (`processing`) by terminating the `yt-dlp` subprocess:

```bash
# Option A: POST /api/v1/cancel with JSON body
curl -X POST http://localhost:8000/api/v1/cancel \
  -H "X-API-Key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"job_id": "550e8400-e29b-41d4-a716-446655440000"}'

# Option B: POST /api/v1/jobs/{job_id}/cancel
curl -X POST http://localhost:8000/api/v1/jobs/550e8400-e29b-41d4-a716-446655440000/cancel \
  -H "X-API-Key: your-api-key"
```

Returns `200 OK` (`status: "cancelled"`), `404 JOB_NOT_FOUND` if the ID is unknown, or `409 JOB_NOT_CANCELLABLE` if the job already finished (`completed` / `failed`).

### Health and metrics

```bash
curl http://localhost:8000/health      # full component check (YouTube probe cached for 30 min)
curl http://localhost:8000/liveness    # fast container liveness probe (no YouTube calls)
curl http://localhost:8000/readiness   # readiness probe (yt-dlp binary + storage)
curl http://localhost:8000/metrics     # Prometheus metrics
```

## Webhooks

Instead of polling `GET /api/v1/jobs/{job_id}`, pass `webhook_url` in `POST /api/v1/download` to receive an HTTP `POST` callback as soon as the job finishes, fails, or is cancelled.

### 1. Enable webhooks on the server

Webhooks are disabled by default and require a hostname or IP allowlist to block SSRF requests to internal services. Configure them in `.env` or `config.yaml`:

```env
WEBHOOKS_ENABLED=true
WEBHOOKS_ALLOWED_HOSTS=bot.example.com,203.0.113.10
WEBHOOKS_SECRET=your-hmac-signing-secret   # optional, enables X-Webhook-Signature
WEBHOOKS_CACHE_DELAY=2.0                   # optional delay (seconds) for cached hits
```

Restart or recreate the container after updating `.env`:

```bash
docker compose up -d
```

### 2. Trigger a download with `webhook_url`

```bash
curl -X POST http://localhost:8000/api/v1/download \
  -H "X-API-Key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
    "webhook_url": "https://bot.example.com/webhooks/ytdlp"
  }'
```

If the file is already cached on disk, the API returns a fresh `job_id` backed by the cached file, skips `yt-dlp`, and sends `job.completed` to `webhook_url` after `WEBHOOKS_CACHE_DELAY` seconds (default `2.0`s, so your caller has time to persist the `202` `job_id` first). If another job is already downloading the same video, the API returns a distinct `job_id` linked to that active download and notifies your `webhook_url` with your own `job_id` as soon as it finishes.

Failed deliveries (non-2xx responses or network errors) retry up to `max_retries` times (default `3`) with `1s`, `2s`, and `4s` backoff, without following redirects.

### 3. Webhook headers and payload

**Headers:**
- `Content-Type: application/json`
- `X-Webhook-Event`: `job.completed`, `job.failed`, or `job.cancelled`
- `X-Webhook-Delivery`: unique delivery UUID
- `X-Webhook-Signature`: `sha256=<hex_digest>` (present when `WEBHOOKS_SECRET` is configured)

**JSON body:**
```json
{
  "event": "job.completed",
  "job_id": "550e8400-e29b-41d4-a716-446655440000",
  "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
  "status": "completed",
  "file_path": "/app/downloads/Me at the zoo-jNQXAC9IVRw.mp4",
  "file_size": 1245184,
  "download_url": "/api/v1/jobs/550e8400-e29b-41d4-a716-446655440000/file",
  "duration": 2.41,
  "error_message": null,
  "completed_at": "2026-12-25T17:22:00.000000+00:00"
}
```

### 4. Verifying `X-Webhook-Signature` (Python example)

```python
import hashlib
import hmac


def verify_webhook_signature(raw_body: bytes, signature_header: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)
```

## Cookie setup (YouTube on a VPS)

YouTube invalidates cookies within hours if you export them from a browser session that stays open (background token rotation) or if you create the session on a home IP and reuse it from a datacenter VPS.

To export a session bound to your server's IP so YouTube doesn't flag an IP change or rotate the token in the background:

### Step 1. Open an SSH SOCKS5 tunnel to your VPS

Run this on your local machine and leave the terminal open while you export:

```bash
ssh -D 1080 user@YOUR_SERVER_IP
```

### Step 2. Launch an isolated Incognito browser through the tunnel

Start a separate Chrome profile routed through `socks5://127.0.0.1:1080` and open `robots.txt` directly so YouTube's feed scripts don't rotate tokens:

**Windows (PowerShell):**
```powershell
& "C:\Program Files\Google\Chrome\Application\chrome.exe" `
  --user-data-dir="$env:TEMP\yt-cookie-profile" `
  --proxy-server="socks5://127.0.0.1:1080" `
  --incognito "https://www.youtube.com/robots.txt"
```

**macOS / Linux:**
```bash
google-chrome \
  --user-data-dir="/tmp/yt-cookie-profile" \
  --proxy-server="socks5://127.0.0.1:1080" \
  --incognito "https://www.youtube.com/robots.txt"
```

### Step 3. Log in, export from `robots.txt`, and close immediately

1. Install [Get cookies.txt LOCALLY](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc) (or [cookies.txt](https://addons.mozilla.org/en-US/firefox/addon/cookies-txt/) on Firefox) and allow it in Incognito (`chrome://extensions`).
2. Sign in with a separate Google account rather than your personal one.
3. Go back to `https://www.youtube.com/robots.txt` and export the cookies in Netscape format as `youtube.txt`.
4. **Close the Incognito window immediately** without clicking "Sign out", delete the temporary profile directory (`$env:TEMP\yt-cookie-profile` or `/tmp/yt-cookie-profile`), and close the SSH tunnel.

### Step 4. Upload and hot-reload on the server

```bash
# Copy to the server
scp ./youtube.txt user@YOUR_SERVER_IP:~/yt-dlp-api/cookies/youtube.txt

# Ensure container user (UID 1000) can read the file
ssh user@YOUR_SERVER_IP "sudo chown 1000:1000 ~/yt-dlp-api/cookies/youtube.txt"

# Hot-reload cookies without restarting the API (also resets the /health cache)
curl -X POST http://localhost:8000/api/v1/admin/reload-cookie \
  -H "X-API-Key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"provider": "youtube"}'

# Optional: validate cookie health and expiry age
curl -X POST http://localhost:8000/api/v1/admin/validate-cookie \
  -H "X-API-Key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"provider": "youtube"}'
```

> **Note:** Each API run copies `cookies/youtube.txt` to a temporary file before invoking `yt-dlp`. If you run `yt-dlp` by hand with `docker exec`, copy `/app/cookies/youtube.txt` to `/tmp/test.txt` first so `yt-dlp` doesn't rewrite the original.

## Architecture

```mermaid
flowchart LR
    C[API consumers] -->|X-API-Key| A[FastAPI app]
    A --> RL[Rate limiter\ntoken bucket per key]
    A --> V[Validation\nURL / format / template]
    A --> Q[Job cache & queue\ndeduplication + concurrency]
    Q --> W[Download worker\nretries + cancellation]
    W --> Y[yt-dlp subprocess\nffmpeg / Node.js 22 / curl-cffi]
    P[bgutil-provider\nPO Token sidecar :4416] --> Y
    Y --> S[(Storage\n1h TTL cleanup)]
    W -->|job.completed / failed / cancelled| WH[Webhook delivery\nHMAC + allowlist]
    A --> M[Prometheus /metrics]
    CK[Cookie service\ntemp copy + hot reload] --> Y
```

## Configuration

Common `.env` / environment variables (full reference: [CONFIGURATION.md](CONFIGURATION.md)):

| Variable | Default | Description |
|----------|---------|-------------|
| `API_KEY` / `APP_SECURITY_API_KEYS` | (required) | JSON array of API keys, e.g. `["key1", "key2"]` |
| `ALLOW_DEGRADED_START` / `APP_SECURITY_ALLOW_DEGRADED_START` | `false` | Start without valid cookies |
| `APP_YOUTUBE_COOKIE_PATH` | `/app/cookies/youtube.txt` | Path to the Netscape cookie file |
| `YTDLP_POT_PROVIDER_URL` | `http://bgutil-provider:4416` | `bgutil` PO token HTTP provider URL |
| `YTDLP_PROXY` | – | Optional HTTP/SOCKS5 proxy for `yt-dlp` |
| `WEBHOOKS_ENABLED` / `APP_WEBHOOKS_ENABLED` | `false` | Master switch for job webhooks |
| `WEBHOOKS_ALLOWED_HOSTS` / `APP_WEBHOOKS_ALLOWED_HOSTS` | `[]` | Comma-separated list or JSON array of allowed webhook hosts |
| `WEBHOOKS_SECRET` / `APP_WEBHOOKS_SECRET` | – | Optional HMAC-SHA256 signing secret |
| `WEBHOOKS_CACHE_DELAY` / `APP_WEBHOOKS_CACHE_DELAY` | `2.0` | Delay in seconds before firing `job.completed` on cache hits |
| `APP_STORAGE_CLEANUP_AGE` | `1` (in `config.yaml`) | Hours before downloaded files are removed |
| `APP_DOWNLOADS_JOB_TTL` | `1` (in `config.yaml`) | Hours to retain completed/failed/cancelled job records |
| `APP_DOWNLOADS_MAX_CONCURRENT` | `5` | Parallel download limit |
| `APP_HEALTH_YOUTUBE_CACHE_TTL` | `1800` | Seconds to cache the `/health` YouTube probe result |

## API reference

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/health` | GET | Full component health check (cached YouTube probe) |
| `/liveness` | GET | Lightweight container liveness probe |
| `/readiness` | GET | Readiness probe (`yt-dlp` + storage) |
| `/metrics` | GET | Prometheus metrics |
| `/api/v1/info` | GET | Video metadata (includes views, likes, comment count, subscribers, formats, subtitles) |
| `/api/v1/formats` | GET | Available video/audio formats |
| `/api/v1/transcript` | GET | Video transcript as JSON, plain text, SRT, or VTT |
| `/api/v1/download` | POST | Start or reuse a download job (async or sync, optional `webhook_url`) |
| `/api/v1/jobs/{job_id}` | GET | Job status, progress, and metadata |
| `/api/v1/jobs/{job_id}/file` | GET | Stream/download the completed media file |
| `/api/v1/jobs/{job_id}/cancel` | POST | Cancel a queued or running job by path ID |
| `/api/v1/cancel` | POST | Cancel a queued or running job via JSON body `{"job_id": "..."}` |
| `/api/v1/admin/validate-cookie` | POST | Validate provider cookies |
| `/api/v1/admin/reload-cookie` | POST | Hot-reload cookies from disk |

OpenAPI docs are served at `/docs` (Swagger UI) and `/redoc`.

## Error codes

| Code | HTTP | Description |
|------|------|-------------|
| `INVALID_URL` | 400 | URL malformed or unsupported |
| `INVALID_FORMAT` | 400 | Format ID invalid |
| `INVALID_TEMPLATE` | 400 | Output template invalid or contains path traversal |
| `FORMAT_NOT_FOUND` | 400 | Requested format not available |
| `WEBHOOK_NOT_ALLOWED` | 400 | Webhooks disabled or target host not in allowlist |
| `AUTH_FAILED` | 401 | API key missing or invalid |
| `VIDEO_UNAVAILABLE` | 404 | Video private, deleted, or geo-blocked |
| `JOB_NOT_FOUND` | 404 | Job ID not found or expired |
| `FILE_NOT_READY` | 404 | Job is not completed yet or has no output file |
| `FILE_NOT_FOUND` | 404 | Output file was already cleaned up from disk |
| `TRANSCRIPT_NOT_FOUND` | 404 | No captions available for the requested language |
| `JOB_NOT_CANCELLABLE` | 409 | Job already reached `completed` or `failed` state |
| `DOWNLOAD_CANCELLED` | 409 | Synchronous download was cancelled while in progress |
| `RATE_LIMIT_EXCEEDED` | 429 | Rate limit reached; check `Retry-After` header |
| `DOWNLOAD_FAILED` | 500 | Download operation failed |
| `PROVIDER_ERROR` | 500 | Video provider error |
| `QUEUE_FULL` | 503 | Download queue at capacity |
| `STORAGE_FULL` | 503 | Insufficient disk space |

## Documentation

| Document | Description |
|----------|-------------|
| [DEPLOYMENT.md](DEPLOYMENT.md) | Docker and Kubernetes deployment guide |
| [CONFIGURATION.md](CONFIGURATION.md) | Complete configuration reference |
| [CHANGELOG.md](CHANGELOG.md) | Version history |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development setup and guidelines |
| [SECURITY.md](SECURITY.md) | Security policy |

## Development

```bash
make setup   # install dependencies + pre-commit hooks
make test    # run the test suite
make check   # format, lint, types, security, tests
```

## System requirements

- Python 3.11+ (local development)
- Docker & Docker Compose (image includes `ffmpeg`, Node.js 22, `curl-cffi`, and `yt-dlp`)
- 1 GB RAM / 2 CPU minimum

## Legal note

Downloading content may violate the terms of service of the platforms involved. This software is provided for lawful use cases (own content, licensed material, public-domain media). You are responsible for how you use it.

## License

[MIT](LICENSE)
