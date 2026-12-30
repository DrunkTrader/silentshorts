# SilentShorts

SilentShorts turns long videos into vertical 9:16 clips for YouTube Shorts, TikTok and Instagram Reels. It is open source under the MIT license, and you run it on your own machine with Docker. There is no watermark and no usage cap. You bring the hardware and your own API keys.

It runs on your own machine for one user: no accounts, no billing, no hosted service.
There is a dashboard, a Telegram bot, a [Google Drive watcher](docs/google.md) that takes videos
from Google Drive and schedules the clips on YouTube, an MCP server and a REST API.

## How it works

1. **Ingest.** Upload a file, or give a URL that yt-dlp downloads.
2. **Transcribe.** TinyASR (Hindi, English, Japanese) or faster-whisper (every other language) writes the transcript with a timestamp for each word.
3. **Find scenes.** PySceneDetect finds the camera cuts.
4. **Pick moments.** Gemini 3.1 Flash-Lite reads the transcript and picks up to 15 moments, 30 to 60 seconds each by default. A local model can do this step instead, see [Run without a Google key](#run-without-a-google-key).
5. **Cut.** FFmpeg cuts each clip.
6. **Reframe.** Each scene gets one of four layouts:
   - Track follows the speaker's face with MediaPipe and YOLOv8.
   - General shows the whole frame over a blurred copy of itself.
   - Split stacks two speakers and puts the captions on the seam between them.
   - Screencast puts the screen above the presenter.

   Gemini picks the layout per video, or you force one in the dashboard.
7. **Finish.** SilentShorts burns in captions and an optional hook line. Gemini can also generate FFmpeg effects for a clip.
8. **Deliver.** Download the clips, or queue them for YouTube. They can be backed up to S3.

Dubbing into more than 30 languages works with your own ElevenLabs key.

## Tweet Card

A layout that frames the clip as a post: your avatar, name and handle on top, a
headline, the video in the middle, and the like and repost counts below. Save your
profile once under Settings and pick the layout for a job. It is drawn with Remotion
and headless Chrome, so it needs `npm ci` in `remotion/` once (Node 20 or newer). If
the card cannot be drawn, the clip falls back to the plain layout.

## Publishing to YouTube

Clips go through one publish queue with a daily cap and a schedule. You drive it from
the dashboard, from Telegram, or let Google Drive fill it.

- [Google accounts](docs/google.md): connect YouTube channels and Google Drive in Settings; drop a video in a folder and its clips go out on a schedule.
- [n8n](docs/n8n.md): drop a video in a Google Drive folder and the clips go out on a schedule.
- [Built-in YouTube receiver](docs/youtube-upload.md): the same uploads without n8n.
- [Drive watcher](docs/drive-pipeline.md): Google Drive intake with rclone, without n8n.
- [Telegram bot](docs/telegram-bot.md): send a link, get the clips, approve or schedule them.

## Quick start

You need Docker with Docker Compose.

```bash
git clone https://github.com/DrunkTrader/silentshorts.git
cd silentshorts
cp .env.example .env    # optional: S3 backup, local LLM, GPU settings
docker compose up --build
```

Open `http://localhost:5175` and enter your API keys under Settings.

The API has no login. `docker-compose.yml` therefore publishes its ports on `127.0.0.1` only. To use SilentShorts from another machine, put a reverse proxy with authentication in front of it instead of opening the ports. Browser pages on other origins are refused unless you list them in `ALLOWED_ORIGINS` (see `.env.example`).

To run it without Docker on Linux (including aarch64) or Windows, see [docs/native-install.md](docs/native-install.md).

## API keys and costs

SilentShorts is free. You pay only for the AI APIs you use.

| Service | Needed for | Cost |
|---|---|---|
| [Google Gemini](https://aistudio.google.com/app/apikey) | Picking moments, layouts, titles, AI effects | Free tier. Paid use is under $0.01 for a 10-minute video. |
| Local LLM (Ollama, LM Studio, vLLM) | Picking moments instead of Gemini | Free, runs on your hardware |
| [ElevenLabs](https://elevenlabs.io) | Voiceover and dubbing | Free tier, then pay per use |
| AWS S3 | Optional backup of clips | About $0.023 per GB |

## Run without a Google key

The clip pipeline makes one cloud call: the moment picker sends the transcript to Gemini. It never sends the video. Point it at any OpenAI-compatible server and the clip pipeline stays on your machine:

```bash
# .env
LLM_BASE_URL=http://host.docker.internal:11434/v1   # Ollama on the host
LLM_MODEL=qwen2.5:14b                                # any chat model that follows instructions
# LLM_API_KEY=...                                    # only if your server checks one
```

This works with Ollama, LM Studio, vLLM, the llama.cpp server, LocalAI and OpenRouter. The dashboard stops asking for a Gemini key once `LLM_BASE_URL` is set.

Two limits apply:

- **Context length.** A scoring call carries three transcript windows, about 2,000 to 3,000 tokens. The detail call carries up to ten, about 5,000 tokens on a long podcast. Ollama defaults to a 4,096-token context and cuts longer input without warning, so run it with `OLLAMA_CONTEXT_LENGTH=16384` or set `num_ctx` in a Modelfile. Raise `LLM_SCORE_BATCH` above 3 only if your context allows it. Models with 7 to 8 billion parameters return valid JSON reliably. 3-billion-parameter models do not.
- **Frames still need Gemini.** The automatic layout picker (`AUTO_LAYOUT`), the on-screen content detector and silent videos all look at frames. Without a Gemini key, the layout falls back to the face-tracking crop, and a silent video fails with a message that says so. Set a Gemini key alongside `LLM_BASE_URL` to get both.

## GPU acceleration (NVIDIA)

The default image runs on the CPU. With an NVIDIA card that has NVENC, such as an RTX 4060, an 8-minute video takes about a minute instead of 5 to 8.

On the host, install the NVIDIA driver so that `nvidia-smi` works, then the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html):

```bash
sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker
docker run --rm --gpus all nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi   # check
```

On Windows, use Docker Desktop with the WSL2 backend and the Windows NVIDIA driver. Do not install a driver inside WSL.

Create `docker-compose.override.yml` next to `docker-compose.yml`. Compose reads it automatically. `GPU: "1"` adds cuBLAS, cuDNN and onnxruntime-gpu to the image, about 2 GB. The `video` capability is required for NVENC.

```yaml
services:
  backend:
    build:
      context: .
      args:
        GPU: "1"
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu, video]
```

Add to `.env`:

```
WHISPER_MODEL=large-v3-turbo
WHISPER_DEVICE=cuda
WHISPER_COMPUTE=float16
FFMPEG_ENCODER=auto           # uses h264_nvenc when it works, else x264
TRANSCRIBE_BACKEND=whisper    # on the card; or parakeet: about twice as fast, 25 European languages, falls back to whisper
ASR_GPU_CONCURRENCY=1
```

Check it:

```bash
docker compose up --build -d
docker exec silentshorts-backend nvidia-smi -L
docker exec silentshorts-backend ffmpeg -hide_banner -f lavfi -i testsrc=size=256x256:rate=1 -frames:v 1 -c:v h264_nvenc -f null -
```

The backend log reports the encoder and the transcription device on the first job. If whisper hits a CUDA error, for example when video memory runs out, it retries once on the CPU. 8 GB of video memory is enough for `large-v3-turbo` at float16 plus the detection models.

[docs/features.md](docs/features.md) covers the optional features and `python -m silentshorts.doctor`, which checks what your install can run.

## Automation

The dashboard is optional. Agents and scripts can call the same pipeline.

### MCP server

SilentShorts has a built-in [MCP](https://modelcontextprotocol.io) server at `/mcp`. Claude, ChatGPT, Cursor and other MCP clients can use it to clip and publish videos.

```bash
# Over HTTP, while the server runs:
claude mcp add --transport http silentshorts http://localhost:8000/mcp

# Over stdio, without the web server (run from the repo root):
claude mcp add silentshorts -- python -m silentshorts.api.mcp_stdio
```

The tools:

- `process_video` takes a URL or an `upload_id`. Pass `captions: false` when the source already has subtitles, and `auto_hook: false` to skip the hook line.
- `create_upload` gives the agent a slot for a local file. The agent uploads the bytes, then calls `process_video`.
- `get_job_status`, `list_clips`, `add_subtitles` and `recut_clip`.

### REST API

The API listens on port 8000 and has no login. The Gemini key comes from `GEMINI_API_KEY` in `.env`, from an `X-Gemini-Key` header, or is not needed when `LLM_BASE_URL` is set.

```bash
curl -X POST http://localhost:8000/api/process \
  -H "Content-Type: application/json" -H "X-Gemini-Key: $GEMINI_API_KEY" \
  -d '{"url": "https://youtube.com/watch?v=...", "acknowledged": true,
       "webhook_url": "https://your-server.com/hooks/silentshorts"}'
```

Interactive OpenAPI docs are at `/docs`.

### Completion webhooks

Pass `webhook_url` to `POST /api/process`, and SilentShorts sends one `POST` when the job finishes or fails. Your n8n, Zapier or cron job does not need to poll.

```json
{"event": "job.completed", "job_id": "...",
 "clips": [{"index": 0, "title": "...", "video_url": "...", "download_url": "..."}]}
```

Pass `webhook_secret` as well, and SilentShorts signs the body in the `X-SilentShorts-Signature: sha256=<HMAC-SHA256 of the body>` header.

### CLI

The `silentshorts` command calls the same API and has no dependencies. Its source is in `cli/`.

```bash
pip install silentshorts   # or: uvx silentshorts
export SILENTSHORTS_API_URL=http://localhost:8000

silentshorts process "https://youtube.com/watch?v=..." --wait
silentshorts clips <job_id>
```

### Agent skill

`skills/silentshorts/SKILL.md` follows the [Agent Skills](https://agentskills.io) standard.

```bash
# Claude Code and most agents: copy the folder into the skills directory
cp -r skills/silentshorts ~/.claude/skills/

# Hermes Agent
hermes skills install DrunkTrader/silentshorts/skills/silentshorts

# OpenClaw
openclaw skills install @DrunkTrader/silentshorts
```

## Configuration

Server settings go in `.env`. `.env.example` lists them all. The common ones:

| Variable | What it does |
|---|---|
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | AWS credentials for S3 backup |
| `AWS_REGION` | AWS region, default `us-east-1` |
| `AWS_S3_BUCKET` | Private bucket for clip backups |
| `MAX_CONCURRENT_JOBS` | Jobs processed at once, default 5 |
| `JOB_RETENTION_SECONDS` | How long finished jobs stay on disk, default 86400 (24 hours) |
| `LLM_BASE_URL` | OpenAI-compatible server for the moment picker. When set, the Gemini key is optional. |
| `LLM_MODEL` | Model name on that server, default `llama3.1:8b` |
| `LLM_API_KEY` | Bearer token for that server, if it checks one |
| `LLM_SCORE_BATCH` | Transcript windows per scoring call, default 3 for a local model and 8 for Gemini |

You enter the API keys in the dashboard: Gemini and ElevenLabs. The browser keeps them in localStorage, obfuscated with a fixed salt but not encrypted, and sends them with each request. Anyone with access to the browser profile can read them.

## Security and limits

- The containers run as a non-root user, `appuser`.
- A queue limits how many jobs run at once (`MAX_CONCURRENT_JOBS`).
- Finished jobs are deleted after `JOB_RETENTION_SECONDS`.
- Uploads are limited to 2 GB.

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python 3.11, FastAPI, google-genai, TinyASR, faster-whisper, ultralytics (YOLOv8), MediaPipe, OpenCV, yt-dlp, FFmpeg, httpx |
| Frontend | React 18, Vite 4, Tailwind CSS 3.4 |
| AI services | Google Gemini or a local LLM, ElevenLabs |
| Infrastructure | Docker Compose, AWS S3 |

## Contributing

Pull requests are welcome. [CLAUDE.md](CLAUDE.md) explains the layout of the code, the test setup and the conventions.

## License

MIT, see [LICENSE](LICENSE). SilentShorts is a fork of [OpenShorts](https://github.com/mutonby/openshorts), see [NOTICE](NOTICE).
