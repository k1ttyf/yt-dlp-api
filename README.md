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
- For datacenter IPs, the stack pairs a real-Chromium `cookie-refresher` sidecar (Xvfb, CDP, optional TOTP 2FA, and SSH-only `noVNC`), `curl-cffi` TLS impersonation, Node.js 22 with `yt-dlp-ejs`, and `bgutil-ytdlp-pot-provider` for Proof-of-Origin (PO) tokens. Public videos download without cookies by default (`COOKIES_ON_DEMAND=true`). When a video requires 18+ age verification or sign-in, `ytdlp-api` uses `cookies/youtube.txt`, which `cookie-refresher` refreshes every 20 minutes and on demand. Container health checks hit `/liveness` so they don't burn YouTube sessions.

## Quick start

### Docker Compose (recommended)

```bash
git clone https://github.com/k1ttyf/yt-dlp-api.git
cd yt-dlp-api

mkdir -p downloads cookies logs

cat > .env << 'EOF'
API_KEY=["your-secure-api-key"]
ALLOW_DEGRADED_START=true
GOOGLE_EMAIL=your-burner-account@gmail.com
GOOGLE_PASSWORD=your-account-password
GOOGLE_TOTP_SECRET=JBSWY3DPEHPK3PXP   # optional, omit if 2FA is off
EOF

sudo chown -R 1000:1000 ./cookies ./downloads ./logs

docker compose up -d --build
curl http://localhost:8000/liveness
```

This starts four containers:
- `ytdlp-api`: the FastAPI service (port `8000`, metrics on `9090`).
- `bgutil-provider`: local PO token generator (`brainicism/bgutil-ytdlp-pot-provider`) used by `yt-dlp` on datacenter IPs.
- `ytdlp-cookie-refresher`: headed Chromium on Xvfb that signs into your Google account, runs YouTube's BotGuard JS every 20 minutes, parks on `robots.txt` to export `cookies/youtube.txt`, and closes the browser between runs so tokens don't rotate in the background.
- `autoheal`: restarts `ytdlp-api` if its `/liveness` probe fails.

### Local development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
export APP_SECURITY_API_KEYS='["your-api-key"]'
export APP_SECURITY_ALLOW_DEGRADED_START=true   # optional: start without cookies
export APP_STORAGE_OUTPUT_DIR="$PWD/downloads"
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

## YouTube authentication and cookies

With `COOKIES_ON_DEMAND=true` (the default), public YouTube videos download without cookies using `bgutil-provider` PO tokens. Cookies are only used when YouTube asks for 18+ age verification or account sign-in.

Refreshing `.youtube.com` `__Secure-1PSIDTS` tokens requires executing Google's BotGuard JavaScript in a real browser. The `ytdlp-cookie-refresher` container handles this automatically: every 20 minutes (and on demand whenever `yt-dlp` reports stale cookies), it launches Chromium on a virtual X11 display (`Xvfb`) with a persistent profile, loads YouTube to roll the session tokens, opens `https://www.youtube.com/robots.txt`, writes `/app/cookies/youtube.txt`, and exits Chromium until the next cycle.

### Option A. Automatic login (`GOOGLE_EMAIL` and `GOOGLE_PASSWORD`)

1. Create a separate Google account (birthday 18+) and keep it signed out on your phone and personal browsers so another active session doesn't rotate its tokens.
2. Optional, recommended for VPS IPs: enable Google Authenticator 2-Step Verification on that account (`Google Account -> Security -> 2-Step Verification -> Authenticator app -> Set up authenticator -> Can't scan it?`) and copy the Base32 secret key (for example `JBSW Y3DP EHPK 3PXP`).
   - `GOOGLE_TOTP_SECRET` is not required if 2FA is disabled on the account; `cookie-refresher` will sign in with `GOOGLE_EMAIL` and `GOOGLE_PASSWORD` alone.
   - Enabling Authenticator 2FA reduces login blocks from datacenter IPs. When an account without 2FA signs in from a hosting provider IP (especially in a different country), Google often stops password-only login with an SMS or device prompt that an automated browser cannot pass. With Authenticator enabled, Google asks for a 6-digit TOTP code instead, which `cookie-refresher` computes from `GOOGLE_TOTP_SECRET` and submits automatically.
3. Add your credentials to `.env` on the server (keep `.env` out of Git):

```env
GOOGLE_EMAIL=your-burner-account@gmail.com
GOOGLE_PASSWORD=your-account-password
GOOGLE_TOTP_SECRET=JBSWY3DPEHPK3PXP   # omit if 2FA is disabled on the account
```

4. Rebuild the stack and check the refresher status:

```bash
sudo chown -R 1000:1000 ./cookies ./downloads ./logs
docker compose up -d --build --force-recreate

# Check refresher health (~15-25s after start)
curl http://127.0.0.1:8085/health

# Trigger an immediate refresh manually if needed
curl -X POST http://127.0.0.1:8085/refresh
```

### Option B. One-time interactive login via `noVNC` over SSH

Use this if you don't want credentials in `.env`, or if `curl http://127.0.0.1:8085/health` reports `"manual_login_required": true` because Google asked for a one-time confirmation on a new server IP:

1. Forward port `6080` from your local machine over SSH:
   ```bash
   ssh -L 6080:127.0.0.1:6080 user@YOUR_SERVER_IP
   ```
2. On the VPS, open the interactive Chromium window:
   ```bash
   curl -X POST http://127.0.0.1:8085/interactive/start
   ```
3. Open `http://localhost:6080/vnc.html?autoconnect=true` in your local browser and sign into the Google account.
4. Once `youtube.com` loads as signed in, `cookie-refresher` switches to `robots.txt`, writes `cookies/youtube.txt`, closes Chromium, reloads `ytdlp-api`, and continues refreshing that saved browser profile every 20 minutes.

> Note on proxies: `YTDLP_PROXY` is empty by default so `ytdlp-api`, `bgutil-provider`, and `cookie-refresher` all connect directly from your VPS IPv4 address. If you set `YTDLP_PROXY` in `.env` (for example to an ISP or residential proxy), Docker Compose passes it to all three containers so PO tokens, cookie refreshes, and downloads share the same exit IP.

## Architecture

```mermaid
flowchart LR
    C["API consumers"] -->|X-API-Key| A["FastAPI app"]
    A --> RL["Rate limiter\ntoken bucket per key"]
    A --> V["Validation\nURL / format / template"]
    A --> Q["Job cache & queue\ndeduplication + concurrency"]
    Q --> W["Download worker\nretries + cancellation"]
    W --> Y["yt-dlp subprocess\nffmpeg / Node.js 24 / curl-cffi"]
    P["bgutil-provider\nPO Token sidecar :4416"] --> Y
    CR["cookie-refresher\nReal Chromium + TOTP + noVNC"] -->|cookies/youtube.txt| Y
    Y -->|on-demand /refresh| CR
    Y --> S[("Storage\n1h TTL cleanup")]
    W -->|job.completed / failed / cancelled| WH["Webhook delivery\nHMAC + allowlist"]
    A --> M["Prometheus /metrics"]
```

## Configuration

Common `.env` / environment variables (full reference: [CONFIGURATION.md](CONFIGURATION.md)):

| Variable | Default | Description |
|----------|---------|-------------|
| `API_KEY` / `APP_SECURITY_API_KEYS` | (required) | JSON array of API keys, e.g. `["key1", "key2"]` |
| `ALLOW_DEGRADED_START` / `APP_SECURITY_ALLOW_DEGRADED_START` | `false` | Start without valid cookies. Without API keys too, and then any key is accepted |
| `APP_YOUTUBE_COOKIE_PATH` | `/app/cookies/youtube.txt` | Path to the Netscape cookie file |
| `COOKIES_ON_DEMAND` / `APP_YOUTUBE_COOKIES_ON_DEMAND` | `true` (in `docker-compose.yml` / `config.yaml`) | Download public videos without cookies; retry with cookies only for 18+ / sign-in videos |
| `COOKIE_REFRESHER_URL` / `APP_YOUTUBE_COOKIE_REFRESHER_URL` | `http://cookie-refresher:8085` | Internal URL of the Chromium `cookie-refresher` sidecar |
| `COOKIE_REFRESH_INTERVAL` | `1200` | Seconds between scheduled Chromium cookie refreshes (default 20 min) |
| `GOOGLE_EMAIL` | – | Google account email for `cookie-refresher` auto-login |
| `GOOGLE_PASSWORD` | – | Google account password for `cookie-refresher` auto-login |
| `GOOGLE_TOTP_SECRET` | – | Optional Base32 key (or `otpauth://` URI) if Google Authenticator 2FA is enabled on the account |
| `YTDLP_POT_PROVIDER_URL` | `http://bgutil-provider:4416` | `bgutil` PO token HTTP provider URL |
| `YTDLP_PROXY` | – | Optional HTTP/SOCKS5 proxy shared by `yt-dlp`, `bgutil-provider`, and `cookie-refresher` |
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
- Docker & Docker Compose (image includes `ffmpeg`, Node.js 24, `curl-cffi`, and `yt-dlp`)
- 1 GB RAM / 2 CPU minimum, see [DEPLOYMENT.md](DEPLOYMENT.md) for sizing tiers

## Legal note

Downloading content may violate the terms of service of the platforms involved. This software is provided for lawful use cases (own content, licensed material, public-domain media). You are responsible for how you use it.

## License

[MIT](LICENSE)
