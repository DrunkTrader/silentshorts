# Drive pipeline

Drop a video into a Google Drive folder. SilentShorts clips it, puts the clips
back on Drive, and adds them to the shared publish queue. A small watcher
process does this with [rclone](https://rclone.org); it is separate from the API.

```
input_silentshorts/<anything>.mp4   ->  clips  ->  output_silentshorts/<video name>-<id>/
                                     source moved to done_silentshorts/<same relative path>
```

Videos (mp4, mov, mkv, webm, m4v, avi) may sit in subfolders. The watcher takes
one video at a time, oldest first. It skips a file younger than
`DRIVE_MIN_AGE_SECONDS` or whose size changed since the last poll, so a video
that is still uploading is never picked up.

## Setup

1. Install rclone on the machine that runs SilentShorts (the release zip from
   rclone.org works without root: put the binary in `~/.local/bin`).
2. Create your own Google OAuth client (Google Cloud console, APIs and
   services, enable the Drive API, create an OAuth client of type Desktop app).
   Using your own client avoids the shared rclone quota.
3. On the OAuth consent screen, publish the app (status **In production**).
   Apps left in Testing expire their refresh token after 7 days.
4. Get a token on a computer with a browser: `rclone authorize "drive" "<client id>" "<client secret>"`.
   It prints a token blob.
5. On the server run `rclone config`: new remote named `gdrive`, type `drive`,
   paste the client id and secret, scope `drive`, set `root_folder_id` to the
   Drive folder that holds the three folders below, answer **n** to auto config
   and paste the token from step 4.
6. Create `input_silentshorts`, `output_silentshorts` and `done_silentshorts`
   in that folder. Check access with `rclone lsd gdrive:`.
7. Copy `deploy/drive-inbox.service.example` to `~/.config/systemd/user/`,
   adjust the paths, and enable it. Or run it by hand:
   `python -m silentshorts.integrations.drive_inbox` (`--once` processes what
   is ready and exits).

rclone keeps its config and tokens in its own config file. SilentShorts never
reads or prints it.

## Environment

| Name | Default | Meaning |
| --- | --- | --- |
| `DRIVE_REMOTE` | `gdrive` | rclone remote name |
| `DRIVE_INPUT` | `input_silentshorts` | folder watched for videos |
| `DRIVE_OUTPUT` | `output_silentshorts` | clips go to `<DRIVE_OUTPUT>/<video name>-<id>/`, where `<id>` is 6 hex characters derived from the Drive file id, so equal names in different folders never collide |
| `DRIVE_DONE` | `done_silentshorts` | finished sources move here, same relative path |
| `DRIVE_POLL_SECONDS` | `120` | wait between polls |
| `DRIVE_MIN_AGE_SECONDS` | `120` | ignore files modified more recently |
| `DRIVE_JOB_POLL_SECONDS` | `10` | wait between job status checks |
| `DRIVE_JOB_TIMEOUT_SECONDS` | `21600` | give up on one job after this long |
| `DRIVE_MAX_ATTEMPTS` | `3` | failed attempts before a file is quarantined |
| `DRIVE_API_BASE` | `http://127.0.0.1:$PORT` | the SilentShorts API |
| `DRIVE_API_OUTPUT_DIR` | `output` | the API's output folder, where finished jobs write `<job id>/`; a relative value is resolved from the watcher's working directory |
| `DRIVE_STATE_DIR` | `.drive_inbox` | ledger and staging files; a relative value is resolved from the working directory, so moving `WorkingDirectory=` moves the ledger (use an absolute path to keep it) |
| `DRIVE_LAYOUT` | unset | layouts sent with every job (else the saved default) |
| `DRIVE_TARGET_CLIPS` | unset | clip count sent with every job |
| `RCLONE_BIN` | `rclone` | path to the rclone binary |

The Tweet Card, layouts and other options come from the saved defaults; the
watcher sends no `tweet_card` field. The watcher copies each clip from
`<DRIVE_API_OUTPUT_DIR>/<job id>/`, so it must see the same folder as the API:
run it from the API's working directory (the example unit has a
`WorkingDirectory=` placeholder for that), or set `DRIVE_API_OUTPUT_DIR` to the
API's output folder as an absolute path.

## Crashes and failures

The ledger (`ledger.json` in the state dir) records each file's step after
every step, keyed by Drive file id, size and modification time. After a crash
or `systemctl stop` the next run resumes the same job, never resubmits a
finished one, copies clips idempotently and enqueues each job once. A source
leaves the input folder only after its clips are on Drive and queued.

A failed attempt leaves the source in the input folder and is retried on the
next poll. After `DRIVE_MAX_ATTEMPTS` failures the file is quarantined: it is
logged, shown in the queue panel's Drive status, and left alone. To retry it,
delete its entry from `ledger.json` (service stopped) or touch the file so its
modification time changes. An unreachable API or a stopped bot does not count
as an attempt; the watcher waits.

## Test without Google

Point a throwaway rclone remote at a local directory:

```
export RCLONE_CONFIG_TESTDRIVE_TYPE=local
export DRIVE_REMOTE=testdrive
export DRIVE_INPUT=/tmp/fake-drive/input_silentshorts
export DRIVE_OUTPUT=/tmp/fake-drive/output_silentshorts
export DRIVE_DONE=/tmp/fake-drive/done_silentshorts
mkdir -p "$DRIVE_INPUT" && cp some.mp4 "$DRIVE_INPUT"
DRIVE_MIN_AGE_SECONDS=0 python -m silentshorts.integrations.drive_inbox --once
```

The unit tests (`pytest tests -k drive`) run the whole flow against a local
rclone remote with a faked API.

## Troubleshooting

- `rclone lsjson failed`: run `rclone lsd gdrive:` as the same user. A token
  that stopped working means the consent screen is still in Testing, or the
  token was revoked; redo steps 3 to 5.
- Nothing happens: check the file is older than `DRIVE_MIN_AGE_SECONDS`, has a
  video extension, and does not sit under a folder named like the output or
  done folder.
- `API unreachable` or `API busy` in the log: the watcher waits and retries.
  The queue endpoints answer 503 while the Telegram bot is off.
- `clip files are gone from the job folder`: the API output folder differs from
  `DRIVE_API_OUTPUT_DIR` (or the unit's `WorkingDirectory=` is not the API's),
  or the job was pruned before the copy ran.
