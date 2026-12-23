# Job concurrency, failure handling and restarts

## Concurrency model

Async job queue with semaphore-based concurrency control, sized by
`MAX_CONCURRENT_JOBS` (default 5). Jobs auto-clean after 24 hours.

The real limit on a GPU host is VRAM, not CPU: each `silentshorts/pipeline/main.py` job holds Parakeet
(onnxruntime CUDA), TransNetV2 (torch, ~2 GB at peak) and an NVENC session. When
the card is full a cut fails as "Generic error in an external library" / exit
187 with 0 bytes, TransNetV2 as CUDA OOM, and the reframe writer as a broken
pipe. The retry in `ffmpeg_utils.cut_clip` waits for a **busy** GPU; it cannot
help with a **full** one. Size `MAX_CONCURRENT_JOBS` against free VRAM first,
then check the CPU.

Guards that keep the card from filling:

- **Release the ASR model after transcribing.** `main.transcribe_video` calls
  `transcribe_backends.release_models()`; so do the in-process transcriptions in
  the API (`/api/subtitle` on a dubbed clip), otherwise the
  ASR singletons live in uvicorn for good. TransNetV2 `empty_cache()`s after each
  pass.
- **Parakeet runs lean** (`transcribe_backends.parakeet_providers`,
  `PARAKEET_VAD_BATCH`=4): 4 VAD segments per encoder batch, CUDA arena
  `kSameAsRequested`, no max cuDNN workspace. Same words, lower peak. Batch 2
  dropped a sentence and int8 was much slower with many words different: both
  rejected.
- **Host-wide transcription slots** (`transcribe_backends.host_asr_slot`,
  `ASR_HOST_SLOTS`, default 2): flock files `output/.asr-gpu-N.lock`, shared by
  every job process.
- **Queue admission** (`app._wait_for_gpu`): a second job starts only when
  `nvidia-smi` reports at least `GPU_MIN_FREE_MB` (4500) free; an idle card
  always starts, and the wait is bounded.

CPU savings that must not be undone (output verified identical by decoded-frame
MD5 + audio):

- `parakeet_session_options()` turns onnxruntime thread spinning off for the ASR
  session only; the VAD must keep `load_vad`'s defaults (see its docstring).
- `frame_sampler.read_at` reads forward once instead of seeking per sampled
  frame in `analyze_scenes_strategy` and `split_layout` (each seek re-decoded the
  GOP).

Speed at equal quality:

- **Cut on the card** (`ffmpeg_utils.cut_clip`, NVDEC → NVENC with
  `-hwaccel_output_format cuda`) for 8-bit 4:2:0 sources; byte-identical to the
  CPU cut. Other sources and a failed GPU cut decode on the CPU.
- **Silero VAD on one CPU thread** (`vad_load_kwargs`): on CUDA it ran one 32 ms
  chunk per launch.
- **Blur at quarter size** (`ffmpeg_utils.blurred_backdrop`).
- **hooked_ + subtitled_ from one ffmpeg** (`hooks.add_hook_to_video(also=)`):
  the editor still needs both files (re-caption walks back to hooked_, hook
  replace to the canonical), so nothing is skipped, only one decode.
- **Cheap cut** (`ffmpeg_utils.INTERMEDIATE`): the cut is decoded again by the
  reframe at once, so on NVENC it uses p1 at a lower `-cq` (`CUT_NVENC_PRESET`,
  `CUT_NVENC_CQ`) instead of p4 + hq + AQ. libx264 keeps its old settings.
- **Thread cap** (`bin/ffmpeg`, first on the image's `PATH`): every ffmpeg gets
  `-threads FFMPEG_THREADS` per input and the same for its filter graphs.
  Uncapped, each one sized its pools to the whole machine, so a few jobs kept
  more runnable threads than cores. Decoding and filtering are deterministic:
  the clips are byte-identical. Unset or 0 = uncapped.
- **Jobs run niced** (`JOB_NICE`, default 10, `app._lower_priority`): under CPU
  pressure the API and the editor endpoints, which run in the API process, go
  first.
- **NVENC encode slots** (`JOB_NVENC_SLOTS`, default 4, `app._job_encode_env`
  → `bin/ffmpeg`): at most that many job ffmpegs encode with NVENC at once,
  host-wide (flock files `output/.nvenc-N.lock`). A few encodes already keep the card's NVENC engines busy; with
  5 jobs × `CLIP_WORKERS` uncapped, dozens of sessions split the same engines
  and starved any other encoder on the card without finishing jobs sooner.
  Exempt: the nvenc probe (`NVENC_SLOTS=0` in its env), pipe-fed encoders,
  and the API process (editor renders). A queued encode runs anyway after
  `NVENC_SLOT_WAIT` (600 s). 0 turns it off.
- **NVENC on p3** (QUALITY, QUALITY_FAST, DELIVERY; was p5, then p4, oct-2026):
  same hq tune and AQs. p3 against p4 on real clips: ~25% less engine time,
  files ~13% larger, SSIM to the source within 0.001; p2 bought little more
  speed for ~21% larger files and p1 is no faster than p2.
- **`CLIP_WORKERS=6`** by default.
- **Decode on the card, keep the CPU's pixels** (`gpu_decode`): the scene
  pass, the sampled frames of the classifiers (`frame_sampler.read_at_path`),
  the trajectory, every reframe segment and the hook/caption/watermark burns
  decode with NVDEC. Frames come down as nv12 and are repacked to yuv420p
  before any other filter (`gpu_decode.DOWNLOAD`): nv12 converted straight to
  BGR differs from the CPU decode, the repacked frame does not. Only 8-bit
  4:2:0 H.264/HEVC without rotation, and only with `GPU_DECODE_MIN_FREE_MB`
  free on the card; any ffmpeg that fails on the card runs again on the CPU.
  Kill switches: `GPU_DECODE=0` (all), `GPU_DECODE_RENDER=0` (encodes only).
- **One-pass GPU render** (`gpu_render` + `osrender/`, GPU image only): the
  reframe render (`reframe_v2.encode_scenes`) runs as a single process that
  keeps the frames on the card (NVDEC -> CUDA kernels -> NVENC) instead of one
  ffmpeg per scene downloading every frame for crop/scale/blur on the CPU and
  a concat. The layers come from the scenes' own filtergraphs
  (`gpu_render.layers_from_graph`, which mirrors ffmpeg's even-coordinate
  overlay/pad/crop and sendcmd's frame timing); output matches the ffmpeg path
  at SSIM >= 0.97 per layout (`tests/test_gpu_render_equivalence.py`). It takes
  an NVENC slot like `bin/ffmpeg`. Unreadable graph, unsupported source, no
  binary or any failure: the scene-by-scene ffmpeg render, unchanged.
  `GPU_RENDER=0` turns it off. Punch-in only renders whole here: ffmpeg's crop
  ends the stream at the first size change a sendcmd makes.
- **Hooked-only picture on demand** (`hooks.materialize`, `HOOK_LAZY`): the
  job's hook + captions pass encodes only what is served (captioned). The hooked-only `hooked_<ts>_<clean>` is needed
  only when the editor re-captions or removes the captions, so the pass keeps
  a recipe (`.hookrecipe_<name>.json` + `.png`: overlay image, position,
  window) and `app._strip_burned_captions` encodes it the first time it is
  asked for, off the event loop; `/api/hook` strips past it without encoding.
  Same filter and encoder as before, so the file is the same. No recipe or a
  failed encode: the walk-back stops as it always did. `HOOK_LAZY=0` encodes
  it in the pass again.
- **Sparse trajectory** (`reframe_v2._sparse_trajectory`, `SPARSE_TRAJECTORY`):
  the detectors look at one frame in `DETECT_STRIDE` plus scene starts, and only
  in TRACK scenes, so only those are scaled and piped (ffmpeg `select`). It
  needs the clip's frame count from the scene pass, kept only when that
  rawvideo pipe repeated or dropped no frame (`dup=`/`drop=` in its report):
  the trajectory counts the frames of a constant-frame-rate pipe, `select`
  counts decoded frames, and the two agree only then. Any mismatch restores the
  camera and runs the full pass.
- **Per-job CPU** (`JOB_CPU` marker at main.py exit, logged by the API as
  `[job-cpu]`): CPU-seconds of the job process plus every ffmpeg it waited for,
  wall time and the GPU decode counters, to compare pipeline versions per job.

Tried and dropped: `scale_cuda`/`scale_npp` for the analysis frames (their
pixels differ from swscale's, so the detectors would see other frames); yt-dlp chunking/concurrent fragments (no
gain). Method for such changes: record Gemini decisions once and replay them,
run old and new code side by side, compare clips by decoded-frame MD5 / SSIM.

## Parakeet writes some English in Cyrillic

`transcribe_backends._repair_script_drift`. Parakeet v3 picks the language per
VAD segment, so on short segments it can spell English phonetically in
Ukrainian/Russian ("Тудей Марк із гана такі сторі") while the file still reads
`en` and the whisper fallback never fires. Segments whose script cannot belong to the file's language are
re-transcribed with whisper forced to that language; any failure keeps the
parakeet text.

## Failures the user should never see (`app.run_job_wrapper`)

- **Auto-retry**: a failed job whose error text is transient (CUDA/OOM, NVENC
  "Generic error in an external library", cublas, Gemini 5xx, "No clips could be
  rendered") is re-queued once after `AUTO_RETRY_DELAY_SECONDS` (30), keeping its
  transcript checkpoint (`AUTO_RETRY_LIMIT`=1). Content failures
  (no audio, private video, no clips found, policy block) are final. Inside a
  job, `silentshorts/pipeline/main.py` retries each failed clip once, alone, after a pause, and renders
  clips best-score first.
- **Shutdown is not failure**: when the server stops, running jobs are killed but
  their manifest stays, so the next start resumes them.
- `/api/status` returns `queue: {position, ahead, eta_seconds}` while queued.

## Cancelling a job (`POST /api/jobs/{id}/cancel`)

A cancel is final: the resume manifest goes. Unknown job 404, a job already
completed / failed / cancelled 409.

- Queued: the status becomes `cancelled`; `process_queue` skips it at dequeue
  and again after it gets a slot (the slot is handed back). The webhook fires
  right away, since no wrapper will run.
- Running: `_kill_job_process` kills main.py and every process below it
  (`ps` tree walk on POSIX, `taskkill /T` on Windows). The child is not in its
  own process group on purpose: Ctrl-C relies on that. `run_job`
  keeps `cancelled` whatever the exit code, so the auto-retry (which would read
  "exit code -9" as transient) never sees a failure; `run_job_wrapper` then
  frees the slot and notifies, as for any finished job.
- Both paths delete `.resume.json` and write `.cancelled`, so a restart neither
  resumes the job nor recovers it as completed.
- `GET /api/jobs/active` lists the queued and processing jobs (`job_id`,
  `status`, `position`, `stage`, `source`, `started_at`, `origin`: `web`,
  `telegram` or `drive`). Work that is not a job is next to the list, never in it
  (the Drive watcher starts a video only when `jobs` is empty): `edits`, `uploads`,
  `drive` (the Drive video being copied) and `waiting` (Drive videos in line).
  `POST /api/jobs/waiting/{file_id}/cancel` takes one that was asked for out of
  the line.

The dashboard treats `cancelled` like a failure (stops polling, shows the
log line). Its "Running now" side panel (`JobsPanel.jsx`) lists all of the above with
Open and Cancel; the Telegram bot has `/jobs`.

## Restarts

- Each job writes `.resume.json` in its folder when it is submitted and removes it
  at every terminal state. At startup `_resume_interrupted_jobs` queues every
  manifest it finds. Max 2 attempts, so a video that crashes the worker cannot
  loop. The environment is rebuilt from the server's own plus the job's options
  (layout, hook, card, language): the manifest holds no API keys.
- `_flag_stop_signals` sets `_stopping` before uvicorn handles SIGTERM/SIGINT.
  systemd signals the job processes at the same moment, and without the flag they
  would be recorded as failed and lose their manifest.
- `silentshorts/pipeline/main.py` leaves `.transcript_checkpoint.json` in the job
  dir, so a resumed job skips transcription (download and moment pick repeat).

## Range jobs in the job directory

A range job leaves `<title>.piece_<n>.mp4` pieces in its directory (kept for
recut, aged out by the source retention sweep like a kept source). While it runs
there is also `<title>.audio.m4a` and `<title>.pieces.json` (which range each
piece holds): a resumed job reuses a piece only when the file
exists and the sidecar has the same range, so the download step is idempotent.
Both are removed when the job finishes.

## Retention and kept clips (`.keep.json`)

The cleanup task (every 5 min) deletes a job directory `JOB_RETENTION_SECONDS`
after its last modification (24 h), never a live job
(`_job_is_active`), and the oldest directories while `OUTPUT_MAX_GB` is
exceeded.

A clip can be protected (`POST /api/jobs/{id}/clips/{index}/keep`
with `{"until": "<ISO 8601 UTC>"}`, clamped to now + 61 days; `DELETE` drops
it; 400 for a past time or an index outside `result.clips`, 404 for an unknown
job). The Telegram bot uses it for scheduled uploads. The
entries live in the job's `.keep.json` (`{"<index>": "<until>"}`, never served:
dot files are refused under `/videos`). Writing it leaves the directory's mtime
alone, so it never restarts the retention clock.

- An expired job with an active keep is **pruned**, not deleted: everything
  goes except the file each kept clip serves (the basename of its `video_url`
  in `/api/status`), `*_metadata.json`, `.cancelled` and
  `.keep.json`. Pruning keeps the directory's mtime and is idempotent. If a
  kept clip resolves to no file on disk, nothing is pruned (logged).
- Once no entry is ahead (expired or deleted), the next sweep deletes the
  directory as before. No `.keep.json` means exactly the old behaviour.
- The size cap prunes a kept job instead of deleting it and logs when it could
  not get under the cap without touching kept clips.
- `/api/status` of a job with `.keep.json` reports a clip whose file is gone as
  `{"gone": true, ...}` without `video_url`. Removed
  clips stay in place rather than being dropped: callers such as the bot
  address clips by position, and a dropped clip would shift every index after
  it onto the wrong file.

## Memory when idle

The API and the Telegram bot are one small process (about 140 MB). Jobs run in
their own process, and the local LLM is loaded by Ollama only while it is used.
Edits (`/api/clip/rerender`, `/cut`, the editor's previews) import the video and AI
libraries into the API process, where they stay. `IDLE_RESTART_MB` (`api/idle.py`)
gives that memory back: over that size and after `IDLE_RESTART_MINUTES` (120) without a request, a
job, an edit or a YouTube upload, the process stops and the service manager starts
it again. Telegram keeps messages meanwhile.
