# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

SilentShorts is an AI-powered vertical video generator that turns long YouTube videos or local uploads into short 9:16 clips for TikTok, Instagram Reels and YouTube Shorts. Google Gemini 3.1 Flash-Lite (`gemini-3.1-flash-lite`, overridable with `GEMINI_MODEL`) picks the viral moments and writes the titles. It ships as self-host (BYOK) and as a Cloud edition (`BILLING_ENABLED`, code under `silentshorts/cloud/`).

## Development Commands

```bash
docker compose up --build        # full stack: backend :8000 (FastAPI), frontend :5175 (Vite proxies the API)

cd dashboard && npm install
npm run dev                      # dev server with HMR (:5173)
npm run build                    # production build (CI runs this)
npm run lint                     # ESLint, --max-warnings 0

pip install -r requirements.txt
uvicorn silentshorts.api.app:app --host 127.0.0.1 --port 8000 --timeout-graceful-shutdown 15   # from the repo root; no login
pytest tests/ -v                 # CI runs this without the heavy ML stack
pytest tests/test_clip_floor.py -v               # one file (add -k <name> for one test)

# Light test env, same as CI (no torch/ultralytics/mediapipe/faster-whisper):
pip install pytest pillow httpx pydantic numpy opencv-python-headless \
  python-dotenv google-genai fastapi boto3 python-multipart
```

- Pipeline modules import the ML stack lazily behind feature gates, and tests exercise the gated-off paths: keep new heavy imports inside functions or CI breaks. The exception is `silentshorts/pipeline/main.py`, which imports torch/ultralytics/mediapipe at module level (and loads YOLO on import); tests that need it go through `tests/main_harness.py`, which stubs them.
- CI (`.github/workflows/`) runs `pytest` (Python 3.11) and `npm run build` (Node 20); it does not lint, so run `npm run lint` yourself.
- Job ids are uuid4 strings. Any route with `{job_id}` in its path declares `dependencies=[Depends(valid_job_id)]` (`silentshorts/api/app.py`; `core.valid_job_id` in `silentshorts/api/routes/`), and test fixtures use uuid-shaped ids; an id like `pending` once matched another user's reserved upload (`uploads/pending_<id>_<name>`).
- `ruff check .` (config in `ruff.toml`) runs in CI and fails on real errors only; `npm run lint` also runs in CI now.
- `remotion/` holds one composition, the Tweet Card, rendered to a PNG with `npx remotion still` (`npm ci` there once). `dashboard/src/remotion/` is separate: the in-browser caption and hook preview/render.
- `cli/` is the `silentshorts` PyPI CLI, published by pushing a `cli-vX.Y.Z` tag matching `cli/pyproject.toml`.

## Pipeline

Ingest (yt-dlp or upload) → transcription (word timestamps) → scene detection → the LLM picks moments (30-60 s by default, up to 90 s) → FFmpeg cut → vertical reframing → effects/subtitles → hook overlay → optional ElevenLabs dubbing → S3/R2 backup → optional social posting via Upload-Post.

## Key Files

The backend is the `silentshorts` package (no `.py` at the repo root). Run everything from the repo root: `output/`, `uploads/` and `split_library/` resolve from the cwd, and repo-root files (fonts, assets, YOLO weights in `assets/models/`) from `silentshorts.paths.PROJECT_ROOT`. The rules below name modules by their short name (`layout_picker.apply()` is `silentshorts.layouts.layout_picker.apply()`).

- `silentshorts/pipeline/main.py`: core processing (transcription, scene detection, clip extraction, reframing). Runs as a child process per job (`python -u -m silentshorts.pipeline.main`).
- `silentshorts/api/app.py`: FastAPI server, job queue, shared helpers and state, restart/resume, and the few routes the rest of the file calls (`/api/status`, project restore, media token).
- `silentshorts/api/routes/`: one `APIRouter` per route group (process, clip editor, overlays, tweet card, slot split, publish queue, uploads...), included at the end of `app.py`. A route module reads shared names as `core.NAME` (`core` is the app module) at call time, so state has one owner and tests that monkeypatch `app_module.NAME` still reach it. A test that needs a name defined in a route module patches that module. `python ops/check_app_refs.py` fails when code reaches a name through the app module that `app.py` no longer has.
- `silentshorts/selection/clip_selection.py`, `silentshorts/layouts/` (`layout_picker.py`, `reframe_v2.py`, `split_layout.py`, `screencast_layout.py`, `camera_inset.py`): moment picking and layouts.
- `silentshorts/render/`: `editor.py` (Gemini FFmpeg effects), `hooks.py` (hook overlays), `subtitles.py` (SRT/ASS, burning), `translate.py` (ElevenLabs dubbing).
- `silentshorts/api/mcp_server.py`, `silentshorts/api/mcp_stdio.py`: MCP over HTTP and stdio (`python -m silentshorts.api.mcp_stdio`).
- `silentshorts/integrations/google_accounts.py`, `drive_watch.py`: the YouTube channels and Google Drive connected in Settings, and the Drive watcher (docs/google.md).
- `silentshorts/integrations/`: Telegram intake bot, YouTube upload receiver (`youtube_upload.py`, docs/youtube-upload.md), the shared publish queue and the Drive watcher.
- `dashboard/src/App.jsx`: main React component; the app opens at `/`.

## Subsystem reference (read before touching)

- Layout picker, reframing modes, hook grounding → `docs/architecture/layouts-and-reframing.md`
- Clip count, silent-footage fallback, local LLM → `docs/architecture/clip-selection.md`
- API endpoints, MCP, webhooks → `docs/architecture/agent-access.md`
- Concurrency/VRAM, auto-retry, restart and resume → `docs/architecture/jobs.md`
- Download routing, yt-dlp clients → `docs/architecture/proxy-routing.md`

## Hard rules

**Layouts and rendering**
- `layout_picker` sends 12 frames at 1024px and asks for a closed choice, never the video and never a measurement.
- `layout_picker.apply()` only adds options: an explicit user choice is never turned off by the model.
- A source that is already vertical skips the picker and classifier and renders TRACK.
- SPLIT captions need ASS with `{\an5}` per word event on the seam; SRT cannot do per-stretch alignment. Preserve `layout_ranges` through recut (`layout_ranges.remap`).
- Mouth activity is normalised per speaker before comparing (`normalise_activity`).
- The reframe render runs in one GPU pass (`gpu_render` + `osrender/`) built from the scenes' own filtergraphs: a layout graph that `gpu_render.layers_from_graph` cannot read silently renders through ffmpeg, so keep new layouts to crop/scale/gblur/overlay/vstack/pad and run `tests/test_gpu_render_equivalence.py` on a GPU. After editing `osrender/src/kernels.cu`, regenerate `kernels.ptx` (see `osrender/README.md`).

**Clip selection**
- The scoring pass ranks every window (global top N), never "choose up to K per batch". The `min_clips` floor is enforced in code.
- `get_visual_clips` is the only stage that sends Gemini the video; past `VISION_SEGMENT_SECONDS` it watches near-equal stretches (`vision_segments`), never one upload of the whole source.

**Jobs, GPU**
- Call `transcribe_backends.release_models()` after any ASR (job processes and in-API transcriptions alike). Size `MAX_CONCURRENT_JOBS` by free VRAM first.
- A job interrupted by a stop keeps its manifest and is resumed at the next start, never marked failed or completed.

**Download proxies**
- Route order is direct → static → paid (per-GB `PROXY_URL`). Never use the paid proxy for non-YouTube URLs, nor for failures another IP cannot fix (`static_failure_warrants_paid`).
- First download attempt with `YOUTUBE_COOKIES`, second anonymous, on every route.
- Keep the explicit `silentshorts/pipeline/yt_clients.py` client list; never put `player_skip: webpage` back. `noplaylist` always; non-video URLs refused by an allowlist.

**Agent access**
- MCP stdio: swap `sys.stdout` for stderr **before importing `app`**, and enter the app lifespan.
- Webhook URLs go through `security_utils.assert_public_url` at submit AND at delivery.
- yt-dlp and server-side scrapes run inside `ssrf_guard.guarded()`: redirects and DNS answers are checked at connect time, not only the submitted URL.

**Single user**
- The API has no login. Bind it to loopback; never add a default that exposes it.
- `/videos` and `/thumbnails` serve only what `media_files.is_servable` allows: job folders also hold transcripts and the resume manifest.

**Public repo**
- This repository is public: no hosts, IPs, server paths, production metrics, business figures or customer data in code, comments, docs or commit messages.

## CI: a green pipeline closes the task, not the push

- Before pushing, run locally what CI runs: `pytest tests/ -v` and `npm run build` (+ `npm run lint`) in `dashboard/`.
- After every `git push`, wait for the commit's workflow and confirm it is green: `ci-wait` if available, or `gh run watch $(gh run list -c $(git rev-parse HEAD) -L1 --json databaseId -q ".[0].databaseId") --exit-status`.
- If it is red: fix, push, check again. Never report the task as done with a red CI.
