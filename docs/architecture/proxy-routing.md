# Download routing (yt-dlp)

## Route order

Downloads go **direct → static ISP proxies (`STATIC_PROXY_URLS`, flat rate) →
per-GB proxy (`PROXY_URL`)**. Both proxies are optional; with neither set every
download is direct.

## yt-dlp clients

**The client list is explicit and shared** (`silentshorts/pipeline/yt_clients.py`: `default,mweb` +
the bgutil PO token provider). With account cookies yt-dlp's own defaults are
`tv_downgraded` + `web`, and on a share of videos both come back UNPLAYABLE /
SABR-only, which yt-dlp reports as "Video unavailable" and looks like an IP ban.
`mweb` needs the PO token and the token needs the webpage: **never put
`player_skip: webpage` back.** Every attempt asks for the 1080p format spec (the
old `best[ext=mp4]` spec was itself the 360p progressive file).

## Cookies: first attempt with, second without

An anonymous request from a datacenter IP gets "Sign in to confirm you're not a
bot" in bursts, while the authenticated one goes through. But with cookies YouTube
answers UNPLAYABLE for every client on a share of videos, while the same video
anonymously on the same IP returns 1080p. So the first attempt on a route carries
`YOUTUBE_COOKIES` and the second drops them.

Settings can add the cookies too (`silentshorts/integrations/youtube_cookies.py`):
a file in the state folder next to the Google sign-ins that keeps only youtube.com
and google.com rows. While it exists it replaces the `.env` value, without a
restart; removing it brings that value back. A job picks up the current cookies
when it starts, and they are never written to its resume manifest.

## When the per-GB proxy is allowed

- For split-screen links **only** when a free route failed for a reason another
  IP can fix (`static_failure_warrants_paid`: bot-check, 403/429, proxy/network
  errors). Never for a private/removed/members-only video, an uploader's country
  block, or a live stream with no duration (those fail the same on every IP).
- **Never for a non-YouTube URL** (Twitch, Kick, Rumble, product pages...).
- Every download passes `noplaylist`: a `watch?v=X&list=...` or mix link
  is the one video the user was watching; otherwise yt-dlp walks the whole list
  and dies on an entry nobody pasted.
- A URL that is not one video is refused by path before any request
  (`yt_clients.youtube_non_video_reason`): `noplaylist` does nothing for those.
  That check is an **allowlist** of the paths that carry a video id, not a
  denylist of known bad pages (hashtag pages and legacy `/<vanity>` channel URLs
  slipped through a denylist).
- `PROXY_URL` in `.env` means a failed free download is retried on the per-GB
  proxy and billed.

## Range jobs: audio first, then pieces

A YouTube URL job downloads **twice** through the same ladder
(`_download_youtube_video`, one attempt plan): first the audio track alone
(`audio_only`, `bestaudio[ext=m4a]/bestaudio`), then, after the clips are
picked, only the padded ranges of video (`ranges`, one yt-dlp session, pieces
re-encoded from their requested start). Same routes, cookies first / anonymous
second, 1080p except 720p on the per-GB proxy, `noplaylist`, ssrf guard.
Audio is required, so it may take the paid route when direct and static fail.
`RANGE_DOWNLOAD=0`, a chosen source range, `--skip-analysis`,
`--transcript` and non-YouTube URLs keep the single full download.

A source with no
audio-only stream stops after one attempt and falls back to the full download.
