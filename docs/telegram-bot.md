# Telegram intake bot

Send a video link (or a small video file) to your own Telegram bot and get the
finished clips back in the same chat. It is a long-polling client of the local
API: no inbound port, no public URL, no bot framework, and every API guard
(URL validation, SSRF checks, signed media links) still applies.

## Setup

1. Create a bot with BotFather and copy its token.
2. Find your chat id (message the bot, then ask the Bot API for updates, or use
   any "get my id" bot).
3. Put these in `.env`, then start the API (`uvicorn silentshorts.api.app:app`):

```
TELEGRAM_INTAKE_TOKEN=<token from BotFather>
TELEGRAM_ALLOWED_CHAT_IDS=<your chat id, comma-separated for several>
```

The bot starts with the API and stops with it. It is off unless the token is set AND the allowlist is not empty.
Messages and button presses get no reply at all unless both the chat id and the
sender's user id are in the allowlist (in a private chat they are the same id;
in a group, list the members' user ids too).

## Use

- Send a link or a video file (up to 20 MB, the Bot API limit for downloads;
  for bigger videos send a link): the bot answers with a settings panel, one
  message it edits in place. Nothing is queued until you press Start.
- After Start it replies "Queued job <id>", then edits that one message with
  the job's stages and how long each took (see Job progress below), then sends
  the best clips and a ⏬ Show more button for the rest (see Clip delivery).
- While the job is queued or processing that message has a 🛑 Cancel job
  button. It asks first (Yes, cancel / No), then calls
  `POST /api/jobs/<id>/cancel` and the message turns to "cancelled". A
  cancelled job is no longer polled and no clips are sent.
- `/jobs` lists the queued jobs (with their place in line) and the running ones
  (with their stage and its time so far, then the last log line unless it holds
  a path), each with a 🛑
  button and the same confirmation; the list is redrawn after a cancel. It
  lists every active job of this server, dashboard ones included.
- `/scheduled` lists this chat's scheduled YouTube uploads (title and local
  time, each with a ❌ cancel button; the list is redrawn after a cancel).
- `/queue` lists the publish queue, the same one the dashboard's Publish queue
  tab shows: clips from Telegram jobs and clips the Drive watcher queued (see
  [drive-pipeline.md](drive-pipeline.md)). Waiting, scheduled and failed clips
  come first (scheduled ones by time), finished ones after; five per page with
  Prev / Next. Each line has the state, the visibility the upload will get
  ("(default)" when it follows the queue default) and the time in
  `TELEGRAM_TIMEZONE`; a clip YouTube forced to private says "kept private by
  YouTube (asked public)". The header counts waiting, scheduled and failed clips
  and today's uploads against the daily cap. Tap a clip for its buttons:
  Approve (pick a time) or Change time (the schedule menu below, including
  typed times), Upload now, Skip, Retry (failed), Unschedule, a visibility
  button that cycles private, unlisted, public for that clip (Follow default
  clears it) and Edit title. Which buttons appear follows the same state table
  as the dashboard. Drive clips have no Telegram message of their own; every
  button works from this panel. An upload refused by the daily cap says why in
  the reply.
  📅 Schedule all pending asks for the first time (the schedule menu's quick
  choices) and then the spacing, every 6, 12 or 24 hours, and schedules every
  waiting clip in queue order. It stops at the first time the schedule refuses
  (past, or more than 60 days ahead) and says how many it scheduled.
- `/visibility` shows the queue's default visibility (private, unlisted or
  public) with one button each; `/visibility public` sets it directly. "Applies
  to videos still in the queue that follow the default." A clip you gave its own
  visibility keeps it. The same setting is in the dashboard.
- `/slots` shows the times of day queued clips go to YouTube, one clip each;
  `/slots 09:00 14:00 19:00` changes them (`TELEGRAM_TIMEZONE`), `/slots default`
  goes back to `PUBLISH_SLOTS`. Clips that already have a time keep it.
- `/channel` picks the YouTube channel new uploads go to, when more than one is
  connected ([google.md](google.md)). Clips that already have a time keep theirs; the
  📺 button in `/queue` changes one clip.
- `/input` lists the videos in the Google Drive input folder; a tap opens the settings
  panel for that one video, and Start queues it ahead of the others. It also turns
  automatic mode on or off.
- `/drive` opens the settings panel for videos from the Google Drive input folder
  ([google.md](google.md)): the same options, Tweet Card details included, without split
  screen, timestamps and privacy. Save applies it from the next video on.
- A Drive clip has no message of its own, so the bot writes when it is on YouTube
  or its upload failed.
- When the Drive watcher queues clips, the bot sends "<n> new clips from <file>
  waiting in the publish queue" with an Open queue button.
- Pick it yourself: `/cut [job] <start>-<end>` (`mm:ss`, `h:mm:ss` or seconds,
  e.g. `/cut 1:20-2:05`) cuts exactly that range as a new clip, and
  `/cut [job] "from words" .. "to words"` finds the two quotes in the job's
  transcript (case, accents and punctuation ignored; Devanagari as typed, and
  Hinglish typed against a Devanagari transcript matches its
  transliteration). Replying to the job's message or to one of its clips with
  the range or the quotes does the same; without either, the latest job is
  used. The range is snapped to word boundaries, must be 5 s to 3 min, and
  must lie in the part of the source the server kept (else the API says so,
  409). It goes through `POST /api/clip/cut`, which renders like the editor's
  re-render and appends the clip to the job; it arrives like any clip, with
  its buttons. No credits.
- `/library` lists the split-screen library with a 🗑 delete button per video
  (it imports the server's import folder first, see below). Send a video or
  a video file with the caption `/save <name>` to add it (name rules as for
  presets).
- `/music` lists the background music tracks, and
  `/music <job> <percent|off>` changes a finished job (see below).
- `/help` shows the commands.

## Job progress

The job message reads like this, edited when the stage changes and at most once
a minute while one runs (never with an unchanged text):

```
Job 06da17f5: picking moments
✅ Queued 0:12
✅ Transcribing 7:40
⏳ Picking moments (3:05 so far)
· Rendering
Total 10:57
```

While a link downloads, a last line says how far it is and is edited every 10 s:

```
⬇️ Downloading audio: 45% of 23 MB, 3.1 MB/s, 0:04 left
⬇️ Downloading: 3 of 8 video parts
```

Most links download twice: the audio first, to pick the clips, then only the parts of
the video those clips need. When nothing arrives for a while the line says so. The
numbers come from `download` in `/api/status`.

Stages follow the dashboard's rules (`dashboard/src/lib/jobStage.js`, kept in
sync by a test): Transcribing covers download and speech recognition, Picking
moments is scoring. A stage starts at the server time (`log_times` of
`/api/status`) of the first log line that moves the job into it, and never
moves back. Queued starts at the server's "Job … queued." line, else at the
time the bot submitted the job (`queued_at` in the state file). On a server
without `log_times` the bot's poll times stand in and durations show `~`.
Done marks every stage ✅ and gives the total; a failed job marks its stage ❌,
a cancelled one 🛑, both keeping the durations so far.

## Settings panel

Each line of the panel is a button that opens its choices (the current one
ticked); picking one edits the panel and goes back.

| Setting | Choices (default first) | Sent to `/api/process` as |
| --- | --- | --- |
| Captions | default, off, or any `subtitles.CAPTION_PRESETS` look | `captions` (`false` or the preset name) |
| Layout | auto, plain crop, split, screencast, speaker cut | `layouts` (`auto`, `none`, ...) |
| Format | vertical, square, horizontal | `output_format` |
| Hook | pill, off, or any `hooks.HOOK_STYLES` style | `auto_hook` + `auto_hook_style` |
| Clips | auto, 3, 5, 8, 10 | `target_clips` (left out for auto) |
| Length | 30-60, 15-30, 30-90, 60-90 s | `clip_min_seconds` / `clip_max_seconds` |
| Language | auto, English, Hindi, Japanese | `language` (`auto`, `en`, `hi`, `ja`) |
| Hindi text | hinglish, devanagari | `hindi_script` (captions and copy of Hindi jobs; see `architecture/hindi.md`) |
| Speech to text | TinyASR, Whisper (`TRANSCRIBE_BACKEND` is the default) | `transcriber`; see `architecture/transcription.md` |
| YouTube privacy | private, unlisted, public | not sent; used by the upload below |
| Split screen | off, on | not sent; applied after the job (below) |
| Music | off, or a saved track, at 5, 10, 15, 20, 30, 50 % or a typed percentage (default 10) | `music_id` + `music_volume`, only with a track |

Actions: Start, Save as preset, Load preset, Cancel. Every button press is
answered; presses from a chat OR a user not in `TELEGRAM_ALLOWED_CHAT_IDS` get
no answer at all (in a group, list the members' user ids too).

## Tweet card details
With layout Tweet Card the panel has a Tweet card details button. It edits the
job's card; ⭐ Save as my default merges the changes into the saved profile
(`GET`/`PUT /api/tweet-card/profile`), the profile the dashboard's Tweet Card
editor reads and writes, so both show the same fields.

| Field | Where in Telegram |
| --- | --- |
| Headline text, footer, date line, stats counts | main menu (type the text, `auto`, `off`, `default`) |
| Display name, handle, avatar | main menu |
| Verified badge | main menu (default, on, off) |
| Highlight mode (auto, marker, none) | 🎨 Style |
| Highlight colour, badge colour | 🎨 Style (`#RRGGBB` or a colour name, `default`) |
| Highlight share (how much of the headline, when Highlight is auto) | 🎨 Style (0 to 100) |
| Stats row on or off | 🎨 Style |
| Menu dots on or off | 🎨 Style |
| Font of the name and handle, headline, stats, date line, footer, captions | 🔤 Fonts, one picker per part: Default, a bundled family, or ⌨️ Type a family name |

Fonts are family names (the bundled ones or any family installed on the
server); font files cannot be set over the API. Reset to defaults clears the
job's changes. Not editable in Telegram or the dashboard: the headline size, text colour and
emoji, footer size and colour, window geometry and watermark, the colour
palette, caption look (size, case, words per chunk, outline, colours,
position), card margin and offset, icons, and the stats labels, range and
seed; set those with `TWEET_CARD_CONFIG` or the saved profile file.

## Split screen

Turning Split screen on opens a sub-menu and forces Format to vertical (the
split renders 9:16 only; the panel says so, and picking another format is
refused until split is off). Start is refused until an extra video is picked.

- Extra video: 📚 Library (the items of `GET /api/slot-uploads` as buttons),
  📤 Send a video (the next video or video file; 20 MB at most, the Bot API
  download limit), or 🔗 Send a link (the next message with a URL: the bot
  never downloads it, it posts the URL to `POST /api/slot-uploads`, and the
  API downloads the first `SLOT_UPLOAD_MAX_SECONDS` under the job download
  rules). A sent video or link is added to the library, so it shows in
  `/library` and counts towards `SLOT_LIBRARY_MAX_ITEMS`.
- Extra video at: bottom (default) or top.
- Ratio: 50/50 or 60/40. The 60% always goes to the clip: with the extra video
  on top the API gets `40/60`.
- Audio: source (default), extra (`upload`) or mix.
- Start offset in the extra video: 0, 10, 30, 60 s, or Type seconds (the next
  text message, a number from 0).

When the job completes, each clip goes through `POST /api/clip/split` (it is
synchronous; the bot waits up to 30 minutes per clip) with the clip in one slot,
the library item in the other, the ratio, audio, offset and `loop: true`. The
bot then reads the clip back from `/api/status` (its `video_url` now names the
split render) and sends that file; the approval buttons and the upload use
it too. If the split fails the plain clip is sent with a short note (an API
4xx detail, otherwise just "the render failed").

The split settings are part of the panel settings, so presets keep them, with
the library item's id and name only. A preset naming an item deleted since
opens with split off for that run and a note in the panel; the preset itself
is unchanged.

## Timestamps

The panel's Timestamps button sets, per job, either Part of video (`source_start` /
`source_end`: the AI picks clips only inside it; at least 60 s, either side may be left
open) or Exact clips (`clip_ranges`, a JSON list of `[start, end]` seconds: one clip per
range, no AI selection, 5 to 90 s each, at most 10, no overlaps; Clips and Length are not
sent). Typed as `1:05-1:40`, `01:05:00 - 01:12:30`, `65-100`, `1m5s-1m40s` (separators
`-`, `–`, `to`; ranges split by commas, semicolons or new lines; `from 2:10` / `to 7:40` for
Part of video). Text after the link in the same message fills the panel (`link 1:05-1:40,
3:12-3:50` is Exact clips, `link from 2:10 to 7:40` is Part of video); a `t=` in the link is
never a range. The settings key is `ts` (`null`, `{"mode": "part", "start", "end"}` or
`{"mode": "exact", "ranges"}`); presets never keep it, and loading a preset leaves the
panel's own.

## Presets

- Save as preset: the next text message is the name (letters, digits, spaces,
  `_` and `-`, up to 32 bytes). An existing name asks before overwriting.
- Load preset: lists the saved presets as buttons.
- `/presets` lists them, `/preset_delete <name>` deletes one,
  `/preset_default <name>` makes new panels start from it. Without a default,
  panels start from the defaults above.

Presets are per chat, in the bot's state file.

## Background music

A track plays under a clip's sound at a percentage of the clip's own loudness
(10 means the same for a quiet song and a loud one). Songs you do not own can
get a copyright claim on YouTube.

**In a job panel** (and in `/drive` and `/input`), the Music row opens: Off, the
saved tracks (✓ on the chosen one), 🔗 Send a link, 📤 Send a file, the volume
buttons and ⌨️ Type a number. Opening it also imports the server's music folder.
Presets and the Drive settings keep the track and the volume. If the track was
deleted meanwhile, the panel says so and turns music off: press Start to go on
without it, or choose again. A Drive video that starts by itself is then made
without music, and the bot says so.

**Adding a track.** After Send a link or Send a file, the next link or file is
added to the library and chosen; it never starts a job. A file is Telegram
audio, a voice message, an audio file or a video (its sound is used), up to
20 MB (the Bot API limit): for a bigger one send a link or add it in the web
app. An audio's performer and title name the track.

**`/music`** lists the tracks with a 🗑 delete button (with a confirm) and offers
the same two ways to add one. Clips that already have a deleted track keep it.

**Finished clips.**

- 🎵 Music under a clip opens the same choice in a new message; ✅ Send updated
  clip applies it and sends the new version. Uploaded and skipped clips have no
  button.
- `/music <job> <percent>` changes the volume of every clip of the job; a clip
  without music gets the job's own track, if it was started with one.
  `/music <job> off` removes the music. Put a clip number before the last word
  for one clip: `/music <job> 2 15`. The updated clips already in the chat are
  sent again; the ones behind Show more arrive updated when asked for.
- `/cut` on a job with music gives the new clip the same track and volume.
- A queued or scheduled clip is uploaded as it is at upload time. Copies saved
  to Drive earlier are not updated.

The bot uses `GET/POST /api/music`, `POST /api/music/import`,
`DELETE /api/music/{id}` and `POST /api/clip/music`.

## Approval and upload to YouTube (webhook receiver)

YouTube upload needs a webhook receiver that implements the multipart
contract below. The API ships one: point `N8N_UPLOAD_WEBHOOK_URL` at
`http://127.0.0.1:<API port>/api/integrations/youtube/upload`, set
`N8N_WEBHOOK_SECRET`, and sign in to YouTube once (setup in
[youtube-upload.md](youtube-upload.md)). An n8n workflow for the same contract is in
[n8n.md](n8n.md); any other compatible receiver works too. With both set, each clip gets the buttons Upload to YouTube,
Skip, Edit title, Schedule upload and 🎵 Music. Without the URL (or with the URL
but no secret) the clips come with 🎵 Music only and `/help` says so.

- Edit title: the next text message becomes the clip's title (100 chars max).
- Upload: the clip's message turns to "⏳ Uploading…", then to
  "✅ On YouTube: <url> (Drive: <link>)", or a short error. A clip already
  uploaded (or uploading) is not sent again. A failed upload can be retried.

### Scheduled upload

🗓 Schedule upload sends the same webhook request later, from the bot itself
(YouTube's `publishAt` is not used: uploads from an unaudited API project stay
private anyway). Times are in `TELEGRAM_TIMEZONE`.

- The menu: in 1 hour, today 20:00 (only while it is still ahead), tomorrow
  09:00, tomorrow 18:00, ⌨️ Type date/time (the next text message,
  `YYYY-MM-DD HH:MM`), « Back. Times in the past or more than 60 days ahead are
  refused (checked again when Yes is pressed).
- A confirmation message follows: "Schedule upload for <weekday, local time>
  (privacy: <job privacy>)?" with ✅ Yes / ✖️ No.
- Once scheduled, the clip says "🗓 Scheduled for <time>" and has ❌ Cancel
  schedule, ⏫ Upload now and ✏️ Edit title. The upload sends the title as it is
  when it runs. Cancelling gives the clip its normal buttons back.
- Each clip has one state: none → `scheduled` → `uploading` → `uploaded` or
  `failed`. A due clip leaves `scheduled` before anything is sent, so a second
  check or an Upload now press cannot send it twice. A failed upload shows the
  error (secrets masked) and the normal buttons again.
- The scheduler runs inside the bot: it checks every 30 s, and once at start.
  An upload whose time passed while the server was down runs at start, and its
  message says "⏰ Ran late: it was scheduled for <time>." (any upload started
  more than 2 minutes after its time says so). Schedules are in the state file,
  so they survive restarts; a clip that was `uploading` when the server stopped
  is not retried by itself (press Upload to YouTube if it did not arrive).
- Job files are deleted `JOB_RETENTION_SECONDS` (24 h) after the job, so a
  confirmed schedule also protects the clip's file: the bot calls
  `POST /api/jobs/<job>/clips/<index>/keep` with `until` = scheduled time + 1
  day, and `DELETE` on the same path when the schedule is cancelled or the
  upload has run (uploaded or failed, scheduled or ⏫ Upload now). If the keep
  call fails the clip is still scheduled and the confirmation says "could not
  protect the file from cleanup; it may be deleted after 24 h". What a keep
  does to the job directory: `docs/architecture/jobs.md`.

The webhook contract a receiver must implement:

- `POST` multipart/form-data to `N8N_UPLOAD_WEBHOOK_URL`, header
  `X-SilentShorts-Secret: <N8N_WEBHOOK_SECRET>`, timeout 10 minutes.
- Fields: `video` (the mp4, fetched from the local API), `title` (100 chars
  max), `description` (the clip's description, else its title; 5000 chars
  max), `tags` (the description's hashtags, comma-separated, may be empty),
  `privacy` (`private|unlisted|public`: the clip's own choice, else the queue default from
  `/visibility`, else the job's panel), `category` (YouTube category id; the
  environment's `YOUTUBE_CATEGORY_ID`, default `22`), `language` (optional
  language code, left out when unset), `job_id`, `clip_index` (0-based, like
  `/schedule`'s API call).
- Answer JSON: `{"ok": true, "drive_link": "...", "youtube_url": "..."}` or
  `{"ok": false, "error": "..."}`; a receiver may add `forced_private` and
  `requested_privacy` when YouTube kept the video private (the clip then says so
  and the bot logs a warning). The error is shown in the chat with the
  secret and the webhook URL masked.

## State file

`TELEGRAM_STATE_PATH` (default `output/.telegram_state.json`), written
atomically:

```
{
  "offset": 0,                      # next getUpdates offset
  "jobs": {"<chat>": ["<job id>"]}, # last 20 per chat, for /schedule
  "panels": {"<chat>": {"<message id>": {"src": {"url": ...} | {"file": {...}}, "s": {settings}}}},
      # a clip's Music message: {"clip": "<job id>:<index>", "head", "s": {"music", "mvol"}}
  "presets": {"<chat>": {"<name>": {settings}}},
  "default_preset": {"<chat>": "<name>"},
  "awaiting": {"<chat>": {"kind": "name" | "overwrite" | "title" | "when"
                          | "split_video" | "split_link" | "split_offset"
                          | "mu_link" | "mu_file" | "mu_vol", ...}},
  "job_settings": {"<job id>": {settings, "queued_at", "msg", "more", "more_sent"}},
      # last 200; queued_at: epoch s; msg / more: the job's status and "Show more" messages
      # (a reply to either names the job for /cut); more_sent: Show more was pressed
  "clips": {"<job id>:<index>": {"chat", "msg", "kind", "i", "title", "why", "conf", "link",
                                 "state", "at", "late", "youtube_url", "drive_link",
                                 "error", "keep"}}  # last 500 (scheduled ones are never dropped)
}
```

A clip's `state` is `""`, `scheduled`, `uploading`, `uploaded`, `failed` or
`skipped`; `at` is the scheduled time (ISO 8601, UTC) while it is `scheduled`;
`late` is the "ran late" note; `keep` is set while the bot holds a cleanup
keep for the clip.

`settings` is `{"cap", "lay", "fmt", "hook", "n", "len", "lng", "hs", "asr", "priv", "spl", "pos",
"rat", "aud", "off", "src", "tc", "ts", "music", "mvol"}`; `src` is `{"id", "name"}` of a
library item or null, `music` the same for a track and `mvol` its percentage. A job's
settings also get `music_off` after `/music <job> off`, so a later `/cut` has none.

## Clip delivery

When a job finishes the bot sends its best `TELEGRAM_TOP_CLIPS` clips (default
3), best first by `rank_score` (then the model's score), then one message
"N more clips — ⏬ Show more". Its button sends the clips this chat has not
received yet, best first, once. `/clips` still resends every clip.

Each clip's caption shows the model's reason ("Why: …", at most 200
characters) and a confidence of 1-5 dots from the clip's place in the job's
global ranking (`confidence` in `/api/status`, from `rank_score`); the reason
gives way first if the caption would pass Telegram's 1024 characters.

By default (`TELEGRAM_SEND_FILES=1`) the bot downloads each clip from the local
API and sends it as a video (or a document), up to 50 MB each (Bot API limit).
That works with no public address. Links are sent only when `PUBLIC_API_URL` is
set and a clip could not be sent as a file (or `TELEGRAM_SEND_FILES=0`): the
signed `download_url` as the API returns it, or `PUBLIC_API_URL` plus the clip
path when there is no media secret.

## Library import folder

Video files (`.mp4 .mov .webm .mkv`) put directly in `SLOT_LIBRARY_IMPORT_DIR`
(default `split_library/` at the repo root, git-ignored) are imported into the
library when the API starts and on `POST /api/slot-uploads/import`
(which `/library` calls). The library name is the file stem. Each file gets the
same checks as an upload; a valid one is moved out of the folder, an invalid
one stays there and is reported by name. Subdirectories and symlinks are never
read.

## Limits

- There is no "process this later" command: jobs start when queued. Schedule the
  posting of a finished clip instead.
- `TELEGRAM_API_BASE` overrides the API address (default
  `http://127.0.0.1:$PORT`).
