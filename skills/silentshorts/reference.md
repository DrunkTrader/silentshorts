# SilentShorts HTTP reference

Base URL: `http://localhost:8000`. No key is needed. The moment picker needs a
Gemini key (in the server's environment or as an `X-Gemini-Key` header) or a local
LLM configured on the server.

The MCP server at `/mcp` wraps these endpoints, so the two paths cannot drift.

## Start a job

`POST /api/process`, JSON body for a URL source (use multipart form fields with
a `file` part to upload a local video instead):

```json
{
  "url": "https://www.youtube.com/watch?v=...",
  "acknowledged": true,
  "layouts": ["auto"],
  "output_format": "auto",
  "target_clips": 4,
  "clip_min_seconds": 30,
  "clip_max_seconds": 60,
  "webhook_url": "https://example.com/hooks/silentshorts",
  "webhook_secret": "change-me",
  "force_low_quality": false
}
```

`acknowledged: true` is the rights attestation and is required. `layouts`
accepts a JSON list or a comma separated string of `auto`, `split`,
`screencast`, `speaker_cut`, `punch_in`. `output_format` is one of `auto`,
`vertical`, `horizontal`, `square`. `target_clips` is 1 to 15;
`clip_min_seconds` 5 to 85 (default 30); `clip_max_seconds` 10 to 90 (default 60) and at least 5 above
the minimum.

Success:

```json
{ "job_id": "0f0a...", "status": "queued" }
```

Quality gate, also HTTP 200:

```json
{ "needs_confirmation": true,
  "quality_check": { "max_height": 480, "min_height": 720, "cookies_invalid": false } }
```

Ask the user, then resubmit the identical body with `force_low_quality: true`.

**400** means the request or the source was refused; `detail` says why.

## Poll a job

`GET /api/status/{job_id}` returns `{"status": ..., "logs": [...], "result": ...}`
where status is `queued`, `processing`, `completed` or `failed`. `result.clips`
appears once completed, each entry carrying `title`,
`video_title_for_youtube_short`, `video_description_for_tiktok`,
`video_description_for_instagram`, `start`, `end` and `video_url`, relative to the
API base.

Poll every 30 to 60 seconds. Prefer a webhook.

## Webhook

Fired once per job, on success and on failure, so a flow never hangs:

```json
{
  "event": "job.completed",
  "job_id": "0f0a...",
  "status": "completed",
  "clips": [ { "index": 0, "title": "...", "video_url": "..." } ]
}
```

A failed job sends `"event": "job.failed"` with an `error` string and no clips.
The URL must be public HTTPS; it is validated at submit time and re-resolved at
delivery time, so a URL that points at a private address is refused. With a
`webhook_secret`, the **raw request body** is signed HMAC-SHA256 and sent as
`X-SilentShorts-Signature: sha256=<hex>`. Verify against the raw bytes, not
against a re-serialized object:

```javascript
const crypto = require('crypto');
const expected = 'sha256=' + crypto
  .createHmac('sha256', secret)
  .update(rawBody)
  .digest('hex');
```

## Restyle captions

`POST /api/subtitle`

```json
{ "job_id": "...", "clip_index": 0, "style": "karaoke", "position": "bottom",
  "font_size": 48, "font_name": "...", "font_color": "#FFFFFF",
  "highlight_color": "#FFE600", "uppercase": true }
```

`style` is `classic` or `karaoke`; `position` is `top`, `middle` or `bottom`.
Only `job_id` and `clip_index` are required.

## Re-cut a clip

`POST /api/clip/rerender`

```json
{ "job_id": "...", "clip_index": 0,
  "segments": [ { "start": 812.4, "end": 831.0 }, { "start": 840.2, "end": 858.9 } ],
  "snap_to_words": true, "reapply_captions": true, "framing": "auto" }
```

Times are seconds in the **original source video**. Segments concatenate in the
order given. `framing` is `auto`, `full` (no side cropping) or `track` (force
subject tracking); omit it to keep the clip's current framing. Anything outside
the clip's original range, or any non-auto `framing`, re-runs the reframe engine
and needs the retained source video.

Full generated API docs: `http://localhost:8000/docs`.
