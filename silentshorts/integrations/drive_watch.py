"""Google Drive in, YouTube queue out: the app's own Drive watcher.

The bot (or the queue-only loop) runs one ``DriveWatch``. Every few minutes it takes
the oldest video of the input folder, makes clips from it through the local API,
saves them in ``done/<video name>/clip_1.mp4`` and puts them in the publish queue;
once every clip of a video is published or skipped it moves that folder to the trash.

One video at a time. Where it is with it is saved in ``queue["drive_run"]`` after
each step, together with the account and the folders it started with, so a restart
goes on from there and a change in Settings only affects the next video.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os

import httpx

from silentshorts.integrations import google_accounts as ga
from silentshorts.integrations import publish_queue as pq

log = logging.getLogger(__name__)
POLL_SECONDS = 20          # while a job runs
ASKED_SECONDS = 30         # between two looks while a video someone asked for waits
FETCH_TRIES = 3
MISSES = 15                # polls in a row without an answer about a job


def wait_seconds() -> int:
    try:
        return max(30, int(os.environ.get("DRIVE_POLL_SECONDS", "300")))
    except ValueError:
        return 300


class VideoFailed(Exception):
    """This video cannot be made into clips; the message says why."""


class DriveWatch:
    def __init__(self, bot):
        self.bot = bot
        self.sleep = asyncio.sleep   # tests replace it

    @property
    def run(self) -> dict:
        return self.bot.data["queue"].get("drive_run") or {}

    def _note(self, run: dict | None, **changes) -> None:
        if run is None:
            self.bot.data["queue"].pop("drive_run", None)
        else:
            run.update(changes)
            self.bot.data["queue"]["drive_run"] = run
        self.bot._save()

    async def loop(self, stop, is_active) -> None:
        while not stop.is_set() and is_active():
            self.bot.drive_wake.clear()
            ready = await self.tick()
            wait = 5 if not ready else ASKED_SECONDS if self.bot.data["queue"].get("drive_asked") else wait_seconds()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.bot.drive_wake.wait(), wait)

    async def tick(self) -> bool:
        """One round; False when the app is still starting. Never raises: what went
        wrong is shown, and tried again later."""
        account = ga.drive()
        if not (account and account["enabled"]):
            self.bot.drive_waiting = []
        if not account and not self.run:
            pq.set_drive_state(None)
            return True
        try:
            async with self.bot.client_factory() as c:
                if (await self.bot._api(c, "GET", "/health"))[0] != 200:
                    return False
                if self.run:
                    await self._video(c, self.run)
                await self._clean(c)
                if account and (account["enabled"] or self.bot.data["queue"].get("drive_asked")):
                    await self._next(c, account)
            self._problem(None)
            pq.set_drive_state("idle" if account and account["enabled"] else None)
        except ga.SignInLost as e:
            await self._tell_once(str(e))
        except (ga.GoogleError, httpx.HTTPError) as e:   # a bad moment: the next round goes on
            why = str(e) if isinstance(e, ga.GoogleError) else "the connection failed"
            log.warning("drive watch: %s", self.bot._safe(why))
            self._problem(why)
        except Exception as e:
            log.warning("drive watch failed: %s: %s", type(e).__name__, self.bot._safe(e))
            self._problem("something went wrong, see the server log")
        return True

    def _problem(self, why) -> None:
        if why:
            pq.set_drive_state("error", self.run.get("name"), why)
        elif self.bot.data["queue"].pop("drive_told", None):
            self.bot._save()

    async def _tell_once(self, why: str) -> None:
        """A lost sign-in waits for the user: say it once, not every round."""
        self._problem(why)
        if self.bot.data["queue"].get("drive_told") != why:
            self.bot.data["queue"]["drive_told"] = why
            self.bot._save()
            await self.bot.notify(f"⚠️ Google Drive: {why}")

    # --- picking a video --------------------------------------------------------
    async def _next(self, c, account) -> None:
        drive, folders = ga.Drive(c, account["id"]), account["folders"]
        videos = await drive.files(folders["input"], videos=True)
        asked = {a["file_id"]: a for a in self.bot.data["queue"].get("drive_asked") or []}
        for ident in set(asked) - {f["id"] for f in videos}:
            self._answered(ident)
            await self.bot.notify(f"⚠️ {asked[ident]['name']} is not in the Google Drive input folder any more.")
        # The ones someone asked for go first; the others only in automatic mode.
        order = list(asked)
        videos.sort(key=lambda f: order.index(f["id"]) if f["id"] in asked else len(order))
        self.bot.drive_waiting = [{"file_id": f["id"], "name": str(f.get("name") or "video")[:200]}
                                  for f in videos] if account["enabled"] else []
        for f in videos:
            if f["id"] not in asked and not account["enabled"]:
                return
            if any(pq.Source.of(r).drive_file_id == f["id"] for r in self.bot.data["clips"].values()):
                await drive.move(f["id"], folders["done"])   # its clips are in the queue already
                if f["id"] in asked:
                    self._answered(f["id"])
                    await self.bot.notify(f"{asked[f['id']]['name']} already has clips in the queue. To make "
                                          "clips from it again, upload a copy.")
                continue
            status, body = await self.bot._api(c, "GET", "/api/jobs/active")
            if status != 200 or body.get("jobs"):
                return   # one job at a time on this server: it waits its turn
            if f["id"] in asked and all(a["file_id"] != f["id"] for a in self.bot.data["queue"]["drive_asked"]):
                return   # taken out of the line while this round looked around
            run = {"file_id": f["id"], "name": str(f.get("name") or "video")[:200],
                   "account": account["id"], "folders": folders, "tries": 0,
                   "options": (asked.get(f["id"]) or {}).get("options")}
            self._note(run)
            self._answered(f["id"])
            await self._video(c, run)
            return

    def _answered(self, ident: str) -> None:
        queue = self.bot.data["queue"]
        queue["drive_asked"] = [a for a in queue.get("drive_asked") or [] if a["file_id"] != ident]
        self.bot._save()

    # --- one video, step by step --------------------------------------------------
    async def _video(self, c, run) -> None:
        pq.set_drive_state("processing", run["name"])
        drive = ga.Drive(c, run["account"])
        try:
            if not run.get("job_id"):
                await drive.move(run["file_id"], run["folders"]["processing"])
                if not run["tries"]:
                    await self.bot.notify(f"📥 Making clips from {run['name']} (Google Drive). "
                                          "/jobs shows its progress.")
                await self._start(c, drive, run)
            clips = await self._clips(c, run)
            await self._copy(c, drive, run, clips)
            source = {"kind": "drive", "name": run["name"], "drive_file_id": run["file_id"],
                      "drive_folder_id": run.get("folder_id"), "drive_account": run["account"]}
            await pq.enqueue(run["job_id"], source, clips, auto_schedule=True, drive_copies=len(run["copied"]))
            with contextlib.suppress(ga.Gone):   # the clips are queued: the original may be gone
                await drive.move(run["file_id"], run.get("folder_id") or run["folders"]["done"])
            self._note(None)
        except (VideoFailed, ga.Gone) as e:
            if run.get("job_id"):
                await self.bot._api(c, "POST", f"/api/jobs/{run['job_id']}/cancel")
            if isinstance(e, ga.Gone):
                self._note(None)
                await self.bot.notify(f"⚠️ {run['name']} was dropped: {e}.")
                return
            with contextlib.suppress(ga.Gone):
                await drive.move(run["file_id"], run["folders"]["failed"])
            self._note(None)
            await self.bot.notify(f"⚠️ {run['name']} (Google Drive) failed: {e}. It is in the failed folder; "
                                  "move it back to input to try again.")

    async def _start(self, c, drive, run) -> None:
        """Stream the video into the app and start its job. A restart starts this over."""
        self._note(run, tries=run["tries"] + 1)
        if run["tries"] > FETCH_TRIES:
            raise VideoFailed("it could not be downloaded from Google Drive")
        status, slot = await self.bot._api(c, "POST", "/api/uploads", json={"filename": run["name"]})
        if status == 0:
            raise ga.GoogleError("the app did not answer")
        if status != 200:
            raise VideoFailed(self.bot._detail(slot))
        r = await c.put(f"{self.bot.api}/api/uploads/{slot['upload_id']}", content=drive.download(run["file_id"]),
                        timeout=httpx.Timeout(120.0, read=600.0, write=600.0))
        if r.status_code != 200:
            raise VideoFailed(_detail(r))
        status, body = await self.bot._api(c, "POST", "/api/process", json={
            **(run.get("options") or self.bot.drive_job_options()), "upload_id": slot["upload_id"], "acknowledged": True})
        if status != 200 or not body.get("job_id"):
            raise VideoFailed(self.bot._detail(body))
        options = run.get("options") or self.bot.drive_job_options()
        if options.get("captions") == "false":   # for a later /cut: that clip has none either
            self.bot.data["job_settings"][body["job_id"]] = {"cap": "off"}
        self._note(run, job_id=body["job_id"])

    async def _clips(self, c, run) -> list:
        """Wait for the job. It survives a restart of the app by itself."""
        misses = 0
        while True:
            status, body = await self.bot._api(c, "GET", f"/api/status/{run['job_id']}")
            state = body.get("status") if status == 200 else None
            if state == "completed":
                clips = (body.get("result") or {}).get("clips") or []
                if not clips:
                    raise VideoFailed("no clips were found in it")
                return clips
            if state in ("failed", "cancelled"):
                last = str((body.get("logs") or [""])[-1])[:200]
                raise VideoFailed("the job was cancelled" if state == "cancelled" else f"the job failed. {last}".strip())
            misses = 0 if state else misses + 1
            if misses >= MISSES:
                raise VideoFailed("its job is gone")
            await self.sleep(POLL_SECONDS)

    async def _copy(self, c, drive, run, clips) -> None:
        """Save the clips in the video's own Drive folder. Best effort: the clips are
        published from this server, so a Drive problem must not hold them back."""
        run.setdefault("copied", [])
        try:
            if not run.get("folder_id"):
                name = os.path.splitext(run["name"])[0] or run["name"]
                self._note(run, folder_id=await drive.create_folder(name, run["folders"]["done"]))
            there = {f["name"] for f in await drive.files(run["folder_id"])}   # saved before a restart
            for i, clip in enumerate(clips):
                name = f"clip_{i + 1}.mp4"
                if name not in there:
                    got = await self.bot._fetch_clip(c, clip)
                    if got is None:
                        continue
                    await drive.upload(got[0], name, run["folder_id"])
                if i not in run["copied"]:
                    self._note(run, copied=run["copied"] + [i])
        except (ga.GoogleError, httpx.HTTPError) as e:
            log.warning("drive copies incomplete: %s", self.bot._safe(e))

    # --- after publishing -----------------------------------------------------------
    async def _clean(self, c) -> None:
        kept = set()
        for item in pq.drive_cleanup():
            try:
                account = ga.drive() or {}
                if item["folder_id"] in (account.get("folders") or {}).values():
                    log.warning("not trashing a main Drive folder")   # it was never a video's own
                    continue
                await ga.Drive(c, item["account"]).trash(item["folder_id"])
            except ga.GoogleError as e:
                kept.add(item["account"])
                log.warning("drive clean-up of %s waits: %s", item["name"], self.bot._safe(e))
                continue
            await pq.drive_cleaned(item["folder_id"])
        in_use = {pq.Source.of(r).drive_account for r in self.bot.data["clips"].values() if not r.get("drive_cleaned")}
        ga.forget_unused_drives(in_use | kept | {self.run.get("account")})


def _detail(r) -> str:
    try:
        return str(r.json().get("detail") or f"HTTP {r.status_code}")[:200]
    except (ValueError, AttributeError):
        return f"HTTP {r.status_code}"
