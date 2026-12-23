# Google accounts: YouTube channels and Google Drive

SilentShorts can publish clips to one or more YouTube channels, and take its videos
from a Google Drive folder. Both are connected in the dashboard, Settings, Google
accounts. No n8n and no command line are needed.

```
Drive input folder ─► clips ─► done/<video>/clip_1.mp4 … and the publish queue
                                        ─► YouTube, one clip per slot
                                        ─► the video's folder goes to the trash
```

## 1. Make a Google app (once per Google account)
1. Sign in to Google with the account that owns the channel or the Drive.
2. Open [Personal mode setup](https://console.cloud.google.com/auth/overview/personal),
   choose **Web application** and add this authorized redirect URI, with the address
   you open SilentShorts at (Settings shows the exact one):
   ```
   http://localhost:8000/api/google/callback
   ```
3. Continue, and keep the client ID and the client secret.
4. In that project enable **YouTube Data API v3** and **Google Drive API**.

A Personal mode app only accepts the account that made it, needs no review and its
sign-in does not expire after a week. For a channel on another Google account, make
an app there too. An External app works as well once it is published (in Testing its
sign-in ends after 7 days).

Google allows `http` only for `localhost`. For a server, open a tunnel
(`ssh -L 8000:localhost:8000 <server>`) and use the dashboard at
`http://localhost:8000` while you connect. Afterwards it is not needed.

## 2. Connect
- **Add a channel**: enter the ID and secret, sign in, pick the channel. Another
  channel of the same account can use the same Google app again.
- **Connect Google Drive**, then paste the links of four folders or press **Create
  them for me**, and tick **Make clips from videos in the input folder**. Turn off an
  n8n or rclone watcher of the same folder first.

The sign-ins are owner-only files in `GOOGLE_ACCOUNTS_DIR` (default
`~/.local/state/silentshorts/google`), outside the repository. The secret and the
tokens are never sent back to the browser. Removing an account here deletes its file;
to end the access at Google too, use your Google account, Security, Third-party
connections (that ends every sign-in made with the same Google app).

## 3. Everything from Telegram
With the [Telegram bot](telegram-bot.md) the dashboard is only needed to connect:

- `/input` lists the videos waiting in the input folder. Tap one to make clips from it
  now with its own settings (Tweet Card, timestamps...), and turn automatic mode on or
  off: when it is off, videos wait until you tap them.
- `/drive` sets how Drive videos are made: layout with Tweet Card and its details,
  captions, number and length of clips, language.
- `/slots 09:00 14:00 19:00` sets the publish times, in `TELEGRAM_TIMEZONE`.
- `/visibility public` and `/channel` set the default visibility and channel.
- `/queue` changes the time, visibility, channel or title of one clip, skips it,
  retries it or uploads it now.
- The bot says when a video starts, when its clips are ready (with a link to their
  Drive folder), when a clip is on YouTube, and what failed.

## How it behaves
- **Channel of a clip.** A clip with a time keeps its channel when the default
  changes. If its channel is removed the upload fails and says so; it never goes to
  another one. The publish times and `YOUTUBE_DAILY_CAP` are shared by all channels.
- **One video at a time**, oldest first, checked every `DRIVE_POLL_SECONDS` (300). A
  restart goes on where it was. A video that fails goes to the failed folder.
- **Clean-up.** A video's folder goes to the trash when each of its clips is uploaded
  or skipped and at least one was uploaded. Google empties the trash after 30 days;
  until then it counts against your storage. The four main folders are never touched.
- **Files on the server.** A Drive clip is kept until it is published or skipped, up to
  61 days, whatever `JOB_RETENTION_SECONDS` says.
- **Long videos.** Up to `MAX_FILE_SIZE_MB` (default 2048). They are streamed to disk.
- **Another Drive account.** The video being worked on, and the clean-up of earlier
  ones, still use the account they came from.

## Troubleshooting
| What you see | What to do |
| --- | --- |
| `redirect_uri_mismatch` | Add the address Settings shows to the Google app. Changes can take from minutes to a few hours |
| `client_user_mismatch` | You signed in with another account than the one that made the Personal mode app |
| Some access was not allowed | Sign in again and tick every box |
| `… is not enabled in your Google project` | Enable that API in the project of this client ID |
| Google ended the sign-in | Connect the account again. An External app in Testing loses it every 7 days |
| A video is not picked up | A job may be running. It must be directly in the input folder, as a video file |
