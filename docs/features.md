# Optional features, the doctor, CPU and GPU

## Feature registry (`silentshorts/features.py`)

The main workflow is `CORE` and can never be switched off: ingest, transcribe,
select, cut, reframe. Everything else is optional. A feature that is off, or
that raises, is skipped with one log line and the job carries on without it.
Call sites use `features.run(name, fn, *args, default=...)` instead of their
own try/except.

| Feature | Default | What it does |
| --- | --- | --- |
| `heatmap_signal`, `twitch_signal` | on | Blend YouTube "most replayed" and Twitch viewer clips into the score |
| `shout_signal`, `chat_signal` | on | Loud-voice moments and chat-replay spikes as score signals |
| `channel_scoring` | off | Scores against the channel's own Shorts |
| `profanity_mask` | off | Stars swear words in captions |
| `game_pin` | on | Keeps a user-given game name in titles |
| `speaker_filter` | off | Drops game-character lines from captions |
| `hinglish` | on | Roman-letter Hindi captions |
| `upload_gate` | on | Score floor and daily cap on auto upload |
| `youtube_upload`, `social_post` | on | Upload to YouTube, post via Upload-Post |
| `dubbing`, `hook_overlay`, `thumbnails` | on | ElevenLabs dubbing, hook overlay, thumbnails |
| `s3_backup`, `telegram` | on | S3/R2 backup, Telegram intake bot |
| `autopilot`, `lifecycle_emails` | on | Also off with `AUTOPILOT_DISABLED`, `LIFECYCLE_EMAILS_DISABLED` |
| `youtube_url` | on | Accept YouTube links; also off with `DISABLE_YOUTUBE_URL` |
| `live_obs`, `byok_web` | off | Live OBS replay-buffer watcher; per-request user keys in Cloud mode |

Switch them with the environment, strongest first:

1. `FEATURE_<NAME>=1` or `=0` (for example `FEATURE_DUBBING=0`) decides alone.
2. `DISABLED_FEATURES=shout_signal,chat_signal` turns those off.
3. The legacy variables above turn their feature off.
4. `ENABLED_FEATURES=live_obs` turns on features that default to off.

## Doctor

```bash
python -m silentshorts.doctor          # table with a plain-words fix per row
python -m silentshorts.doctor --json   # the same rows as JSON
```

Each row is `{name, status, detail, fix}` with status `ok`, `warn`, `fail` or
`skip`. It covers Python, ffmpeg (libass, NVENC), ffprobe, yt-dlp, the GPU,
which device each stage uses right now, CPU cores, free disk in `output/`
(warns under 10 GB), the Gemini key (set or unset, never the value), the
optional integrations and the feature table. A check that crashes becomes one
`fail` row; the others still run. The exit code is 1 only when Python, ffmpeg
or ffprobe fails. `silentshorts.doctor.run_checks()` returns the rows.

## CPU and GPU

Everything runs on a CPU-only machine. With an NVIDIA card each stage moves
to it on its own condition, and the doctor's `device:` rows show the result:

| Stage | On the GPU when |
| --- | --- |
| Transcription | `WHISPER_DEVICE=cuda` (default `cpu`). A CUDA error retries on the CPU. |
| Scene detection | TransNetV2 with `TRANSNETV2_DEVICE=auto` (default) and a CUDA build of torch |
| Encoding | `FFMPEG_ENCODER=auto` (default `x264`) and the one-time `h264_nvenc` probe passes |
| Decoding | `GPU_DECODE` on (default), an 8-bit H.264/HEVC source and `GPU_DECODE_MIN_FREE_MB` free on the card |
| Reframe render | `osrender` is installed, `FFMPEG_ENCODER=auto`, NVENC works and the source decodes on the card. `GPU_RENDER=0` turns it off. |

The Docker image is CPU-only unless it is built with `GPU=1`.
`docker-compose.gpu.yml` does that, reserves the card for the backend and sets
`FFMPEG_ENCODER=auto` and `WHISPER_DEVICE=cuda`:

```bash
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up --build
```

## Local LLM threads (`LLM_CPU_FRACTION`)

`llm_backend.cpu_thread_cap()` is `LLM_CPU_FRACTION` (default 0.7) times the
core count, at least 1. The doctor's `cpu` row shows it.
SilentShorts does not send it. Ollama's OpenAI-compatible `/v1` endpoint drops
`options.num_thread`. Measured on Ollama 0.34, only the native `/api/chat`
started the model with a thread flag. To cap Ollama, either put
`PARAMETER num_thread <cap>` in the model's Modelfile (inferred: Modelfile
parameters land in the same option, not measured), or limit the Ollama
service's CPU (`CPUQuota=` on a systemd unit, `cpus:` in compose). On 2 cores
a thread cap can only express 50% or 100%; a CPU quota can express 70%.
