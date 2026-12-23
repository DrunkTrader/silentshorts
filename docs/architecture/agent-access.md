# API endpoints and agent access (MCP, webhooks)

The API has no login: whoever reaches it can use it. Keep it on loopback.

## Main endpoints

- `POST /api/process`: submit a link, a file or an `upload_id`. Optional
  `source_start` / `source_end` (seconds) clip only that stretch;
  `clip_ranges` (`[[start, end], ...]`) cuts exactly those clips with no AI.
- `POST /api/uploads`, then `PUT` the bytes to the returned URL: upload a file
  first and process it by `upload_id`.
- `GET /api/status/{job_id}`: status, logs, clips. `GET /api/jobs/active`: what
  runs now. `POST /api/jobs/{job_id}/cancel`.
- `POST /api/edit`, `/api/subtitle`, `/api/hook`, `/api/translate`,
  `/api/clip/rerender`, `/api/clip/reframe`, `/api/clip/split`: edit a clip.
- `/api/tweet-card/*`: the saved Tweet Card profile, avatar and preview.
- `/api/slot-uploads`: the split-screen library.
- `/api/publish-queue`: the Telegram / Drive / YouTube queue.
- `POST /mcp`: MCP server (JSON-RPC), the pipeline as agent tools.

`/docs` has the full list.

## MCP server (`silentshorts/api/mcp_server.py`)

Stateless Streamable-HTTP JSON-RPC at `/mcp`, no SDK dependency. Each tool calls
back into this same app in-process (`httpx.ASGITransport`), so it can never drift
from the REST behaviour.

`silentshorts/api/mcp_stdio.py` serves the same tools as a subprocess, for hosts
that only launch MCP servers as a command. Two invariants:

- `sys.stdout` is swapped for stderr **before `app` is imported**: the pipeline
  prints everywhere and one stray line corrupts the JSON-RPC stream.
- The app's lifespan is entered (`router.lifespan_context`), which
  `ASGITransport` does not do on its own.

## Webhooks

`POST /api/process` takes `webhook_url` + optional `webhook_secret`
(HMAC-SHA256, `X-SilentShorts-Signature`). The URL is validated with
`security_utils.assert_public_url` at submit AND at delivery (DNS rebinding), so
a service on the same machine cannot be a webhook target: poll the status
instead. Fired once per job; survives a restart via the resume manifest.
`PUBLIC_API_URL` sets the absolute-URL base when behind a proxy.

## Media files

`/videos` and `/thumbnails` serve deliverables only (`media_files.is_servable`):
job folders also hold transcripts, metadata and the resume manifest, which
carries the caller's webhook secret.
