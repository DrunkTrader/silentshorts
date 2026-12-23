---
name: silentshorts
version: 2.0.0
description: Turn long videos (podcasts, webinars, streams) into vertical 9:16 clips with subtitles and re-cut them, via the user's own SilentShorts server (MCP or REST). Use when the user wants to clip a video into shorts, reels or TikToks, restyle captions, or trim a clip SilentShorts made.
metadata:
  openclaw:
    emoji: "🎬"
  hermes:
    category: media
    tags: [video, clips, shorts, automation]
---

# SilentShorts: clip video

SilentShorts turns a long video into vertical 9:16 clips (30-60s each) with
word-level subtitles burned in, reframed so the speaker stays in shot. It runs on
the user's own machine. One job takes minutes, not seconds: submit, then poll.

## Connect

The server has no login and listens on `http://localhost:8000` by default.

- **MCP** (streamable HTTP): `http://localhost:8000/mcp`. Tools: `process_video`,
  `create_upload`, `get_job_status`, `list_clips`, `add_subtitles`, `recut_clip`.
- **REST**: same base URL. Exact payloads are in `reference.md`; read it before
  the first HTTP call.

## The core loop

1. Submit: `POST /api/process` with JSON `{"url": "...", "acknowledged": true}`.
   Returns `{"job_id": ...}` immediately.
2. Poll `GET /api/status/{job_id}` every 30-60s; the response is
   `{"status", "logs", "result"}` and `result.clips` appears on completion. A
   caller with a public URL can pass `webhook_url` instead: one POST when the job
   ends, completed or failed. If a secret was set, verify
   `X-SilentShorts-Signature: sha256=<hex>` = HMAC-SHA256 of the raw body.
3. Restyle captions if asked: `POST /api/subtitle` with `{"job_id",
   "clip_index", "style"}` (`classic` or `karaoke` word highlighting).

## The choices the API cannot make for you

**How many clips.** Leave `target_clips` unset by default: the AI decides, and
most videos yield two to six. It is a target (1-15), not a guarantee.

**Clip length.** `clip_min_seconds` / `clip_max_seconds` default to 30 and 60.
The max must sit at least 5 seconds above the min.

**Aspect.** `output_format` is `auto` (vertical 9:16), `vertical`, `horizontal` or
`square`. It is not a resolution.

**Layouts.** Leave `layouts` empty unless you know the footage. `["auto"]` lets one
AI call pick between no change, a screencast layout and a split layout. The rest
are manual: `split` stacks two people visible in the *same* frame; `screencast` is
for scenes whose meaning lives outside the centre (a demo, slides); `speaker_cut`
hard-cuts to whoever is talking; `punch_in` is a subtle push that composes with the
others; `tweet_card` frames the clip as a social post.

**Re-cutting.** `recut_clip` (`POST /api/clip/rerender`) takes an ordered list of
segments in seconds **of the original source video**, not of the clip. Pass
`snap_to_words: true` so the boundaries land on word edges.

## A response that is not a failure

**`needs_confirmation`** comes back with HTTP 200: the best available source
resolution is below the quality gate. Ask the user, then resubmit the same body
with `force_low_quality: true`. Never retry automatically.

## Rules

- Only submit videos the user has rights to; `process_video` requires the
  `confirm_rights` acknowledgement and that is deliberate.
- `recut_clip` replaces the clip's current render: confirm first.

## CLI shortcut

`uvx silentshorts process <url> --wait`, then `silentshorts clips <job_id>`.
`SILENTSHORTS_API_URL` points it at another address.
