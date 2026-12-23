# Google Drive to YouTube with n8n

Drop a video into a Google Drive folder. SilentShorts cuts it into clips, gives
each clip a publish time, and uploads it to YouTube when that time comes.
[n8n](https://n8n.io) does the Google part, so you connect Google in a browser
and need no rclone and no command-line sign-in.

```
Drive input folder ─► SilentShorts makes clips ─► publish queue ─► YouTube
       └─► processing ─► done/<video>/clip_1.mp4 …   (one clip per slot)
                         (or failed)                      └─► folder to the trash
```

Three workflows, all in `integrations/n8n/`:

- **Drive to clips** (`drive-to-clips.json`): every 5 minutes it takes the oldest
  video in the input folder, sends it to SilentShorts, waits for the clips,
  saves them in the video's own folder in `done` and queues them with a publish
  time.
- **YouTube upload** (`youtube-upload.json`): receives each clip from the queue
  when it is due, uploads it and answers with the link.
- **Drive clean-up** (`drive-cleanup.json`, optional): every 15 minutes it moves
  the folder of each fully published video to the Drive trash.

The publish queue in SilentShorts owns the schedule. You see and change it in the
dashboard's Publish queue tab (or with `/queue` in Telegram).

## Setup

You need SilentShorts running on a Linux server, Docker, and a Google account
with a YouTube channel.

### 1. Settings in SilentShorts

Add these to `.env`:

```
N8N_UPLOAD_WEBHOOK_URL=http://127.0.0.1:5678/webhook/silentshorts-youtube
N8N_WEBHOOK_SECRET=<a long random text, for example from: openssl rand -hex 32>
# publish times of day, one clip each (this is the default)
PUBLISH_SLOTS=09:00,14:00,19:00
# the timezone of those times, for example Europe/Madrid (default UTC)
TELEGRAM_TIMEZONE=UTC
# private, unlisted or public (default private)
YOUTUBE_DEFAULT_PRIVACY=private
```

If the API does not run on port 8000, also set `PORT=<its port>`: the queue reads
each clip from the API on that port.

Restart the API. `curl http://127.0.0.1:8000/api/publish-queue` must answer with
`"items"`, not `bot not running`. A Telegram bot is not needed. If you have one,
it keeps working and shows the same queue.

**To publish for everyone**, set `YOUTUBE_DEFAULT_PRIVACY=public`. A visibility
picked in the dashboard or with `/visibility` wins over this value. Start with
`private` until a test clip looks right.

### 2. Start n8n

From the SilentShorts folder:

```
docker compose --env-file .env -f integrations/n8n/docker-compose.yml up -d
```

n8n listens on the server's own address only. From your computer, open a tunnel
and keep it running:

```
ssh -L 5678:127.0.0.1:5678 <user>@<server>
```

Open <http://localhost:5678> (exactly this address, Google checks it later) and
create the owner account n8n asks for.

### 3. Google Cloud project

In the [Google Cloud console](https://console.cloud.google.com):

1. Create a project.
2. APIs & Services, Library: enable **Google Drive API** and
   **YouTube Data API v3**.
3. OAuth consent screen: user type **External**, then fill in the app name and
   your email.
4. Audience: press **Publish app** so the status is **In production**. In
   Testing, Google ends the sign-in after 7 days and uploads stop.
5. Credentials, Create credentials, OAuth client ID, type **Web application**.
   Under Authorized redirect URIs add exactly:

   ```
   http://localhost:5678/rest/oauth2-credential/callback
   ```

   Keep the client ID and client secret for the next step.

### 4. Credentials in n8n

In n8n, Credentials, Create credential. Make three:

| Type | What to enter |
| --- | --- |
| Google Drive OAuth2 API | client ID and secret, then **Sign in with Google** |
| YouTube OAuth2 API | the same client ID and secret, then **Sign in with Google** with the channel's account |
| Header Auth | Name `X-SilentShorts-Secret`, Value = your `N8N_WEBHOOK_SECRET` |

Google warns that the app is not verified. It is your own app: choose Advanced,
then continue, and allow the access.

### 5. Import the workflows

Create four folders in Google Drive: input, processing, done and failed.

In n8n, create a workflow, open the ⋯ menu, **Import from file**. Do this for each
file.

1. **YouTube upload**: pick the Header Auth credential in `Clip arrives` and the
   YouTube credential in `Upload to YouTube` and `Read back visibility`. Publish
   (activate) the workflow.
2. **Drive to clips**: open `Settings` and paste the links of the four folders (in
   Drive: right click, Share, Copy link). Pick the Drive credential in the
   Google Drive nodes and in `Download video`. Publish the workflow.
3. **Drive clean-up**, if you want it: set `api_base` in `Settings`, pick the Drive
   credential in `Move folder to trash` and publish it.

`Settings` is the only node to edit:

| Field | Meaning |
| --- | --- |
| `input_folder`, `processing_folder`, `done_folder`, `failed_folder` | folder links |
| `api_base` | the SilentShorts API, change it if yours is not on port 8000 |
| `job_options` | extra options for `/api/process`, for example `{"target_clips": 5, "layouts": "split"}`. They win over what `/drive` saved in Telegram. Empty uses that, else the defaults |
| `job_timeout_hours` | give up on a video after this long (default 12) |

### 6. Test with one short video

Put a video of 1 to 3 minutes in the input folder. Within 5 minutes it moves to
processing, and when the clips are ready to done. The clips are then in the
dashboard's Publish queue tab with a time. Press **Upload now** on one to test
YouTube without waiting.

The workflow tells SilentShorts that you own each video or may use it. Only put
such videos in the folder.

## Everything from Telegram
With the [Telegram bot](telegram-bot.md) on, the dashboard is not needed:

- `/drive` opens the settings panel for Drive videos (layout with Tweet Card and
  its details, captions, number and length of clips, language). Save it once;
  every later video uses it.
- `/slots 09:00 14:00 19:00` sets the publish times, `/slots default` goes back to
  `PUBLISH_SLOTS`. Clips that already have a time keep it.
- `/visibility public` sets the visibility; `/queue` changes the time, visibility
  or title of one clip, skips it, retries it or uploads it now.
- The bot says when a video starts, when its clips are ready (with the link of
  their Drive folder), when a clip is on YouTube, and when something fails.

## How it behaves
- **Clips in Drive.** `done/<video name>/` holds `clip_1.mp4`, `clip_2.mp4`… and the
  original video. If saving a clip to Drive fails, the clips are queued anyway and
  the bot says how many are missing.
- **Clean-up.** A folder goes to the trash when each of its clips is uploaded or
  skipped and at least one was uploaded. A failed clip holds it back. Google empties
  the trash after 30 days; until then the files count against your storage.
- **Files on the server.** A Drive clip is kept until it is uploaded or skipped, up
  to 61 days, whatever `JOB_RETENTION_SECONDS` says.
- **Long videos.** A video may be up to `MAX_FILE_SIZE_MB` (default 2048).

- **Slots.** Each new clip gets the first free time in `PUBLISH_SLOTS`, up to 60
  days ahead. A time that already has a clip is skipped, and so is a day (UTC)
  that has reached `YOUTUBE_DAILY_CAP` (default 6). Clips that find no slot wait
  in the queue without a time, and the run shows red and says so.
- **One video at a time.** While SilentShorts works on any job, new videos wait in
  the input folder. A video that fails moves to the failed folder, with the
  reason in n8n under Executions. The next videos carry on. To retry, move the
  file back to the input folder.
- **No duplicates.** A video whose clips are in the queue is not processed again:
  put back in the input folder, it goes straight to done. To clip it again on
  purpose, upload a copy.
- **Failed uploads** stay in the queue as failed, with the reason. They are not
  retried by themselves, because YouTube may have received the video: check the
  channel, then press Retry.
- **Restarts.** The waiting survives a restart of n8n. If n8n stops in the middle
  of a download, the video stays in processing: move it back to input.
- **Why not the Google Drive Trigger node.** It reports only files created since
  its last check. It misses videos you move into the folder and never retries.

Do not run the [rclone watcher](drive-pipeline.md) on the same input folder. The
built-in [YouTube receiver](youtube-upload.md) stays available: it replaces the
YouTube upload workflow, not both.

## Quota and visibility

Google's current reference gives a project 100 uploads a day. Older projects may
still have a limit of about 6, which is why `YOUTUBE_DAILY_CAP` is 6. The Quotas
page of the Cloud console shows yours.

Since November 2026 Google no longer locks uploads from unverified projects to
private ([revision history](https://developers.google.com/youtube/v3/revision_history)).
Your channel's settings can still do it. The queue then marks the clip as kept
private, and you change it in YouTube Studio.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| `redirect_uri_mismatch` from Google | The redirect URI in the Google client must be the one in step 3, and n8n must be open at `http://localhost:5678` |
| Google sign-in stops working after a week | The consent screen is in Testing. Publish the app, then sign in again in both Google credentials |
| `Read publish queue` fails with 503 | Set `N8N_UPLOAD_WEBHOOK_URL` and `N8N_WEBHOOK_SECRET`, restart the API |
| `Read publish queue` cannot connect | The API is not running, or `api_base` has the wrong port |
| Clip failed: `n8n answered HTTP 403` | The Header Auth value differs from `N8N_WEBHOOK_SECRET` |
| Clip failed: `unknown error` or `n8n did not answer` | The YouTube upload workflow is not published, or n8n is not running |
| Clip failed: `YouTube: Forbidden` | The daily quota is used up, YouTube Data API v3 is not enabled, or the account has no channel. Then press Retry on the clip |
| A video is not picked up | SilentShorts may be busy with another job. Otherwise it must be directly in the input folder, and Drive must list it as a video |
| A video stays in processing | Look under Executions. If no run is waiting for it, move it back to input |
| `the job took too long` | Raise `job_timeout_hours` |
| Clips have no time | The run's message says why: uploads are off, or no free slot in 60 days |
