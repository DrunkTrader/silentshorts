"""Drive inbox watcher: videos in a Drive folder become clips on Drive and queue items.

    python -m silentshorts.integrations.drive_inbox [--once]

Each video moves through new -> stable -> downloading -> processing ->
uploading_clips -> done, or failed once it has used up its attempts. The ledger
records the state after every step, so a crash at any point resumes where it
stopped and never reprocesses a finished source or duplicates its clips.
"""
import argparse
import glob
import hashlib
import json
import logging
import os
import shutil
import signal
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Optional
from urllib.parse import urlparse

import httpx

from silentshorts.integrations.drive_rclone import DriveFile, DriveLayout, Rclone, RcloneError
from silentshorts.pipeline.jsonfile import write_json_atomic

log = logging.getLogger("drive_inbox")

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
TERMINAL_FAILURES = {"failed", "cancelled"}


class State(str, Enum):
    NEW = "new"
    STABLE = "stable"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    UPLOADING_CLIPS = "uploading_clips"
    DONE = "done"
    FAILED = "failed"


class Retryable(Exception):
    """Not the file's fault (API down, bot off, shutdown): wait and try again without counting an attempt."""


@dataclass
class Config:
    api_base: str = "http://127.0.0.1:8000"
    poll_seconds: float = 120.0
    min_age_seconds: float = 120.0
    job_poll_seconds: float = 10.0
    job_timeout_seconds: float = 6 * 3600.0
    max_attempts: int = 3
    state_dir: str = ".drive_inbox"
    api_output_dir: str = "output"
    layout: str = ""
    target_clips: str = ""

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env

        def num(name, default):
            try:
                return float(env.get(name) or default)
            except ValueError:
                return default
        return cls(
            api_base=(env.get("DRIVE_API_BASE") or f"http://127.0.0.1:{env.get('PORT') or '8000'}").rstrip("/"),
            poll_seconds=num("DRIVE_POLL_SECONDS", cls.poll_seconds),
            min_age_seconds=num("DRIVE_MIN_AGE_SECONDS", cls.min_age_seconds),
            job_poll_seconds=num("DRIVE_JOB_POLL_SECONDS", cls.job_poll_seconds),
            job_timeout_seconds=num("DRIVE_JOB_TIMEOUT_SECONDS", cls.job_timeout_seconds),
            max_attempts=int(num("DRIVE_MAX_ATTEMPTS", cls.max_attempts)),
            state_dir=env.get("DRIVE_STATE_DIR") or cls.state_dir,
            api_output_dir=env.get("DRIVE_API_OUTPUT_DIR") or cls.api_output_dir,
            layout=env.get("DRIVE_LAYOUT") or "",
            target_clips=env.get("DRIVE_TARGET_CLIPS") or "")


def output_name(f: DriveFile) -> str:
    """The Drive output folder of a source: its stem plus a short suffix of its
    Drive id (or path), so two videos with the same stem never share a folder."""
    suffix = hashlib.sha1((f.id or f.path).encode()).hexdigest()[:6]
    return f"{os.path.splitext(f.name)[0]}-{suffix}"


def file_key(f: DriveFile):
    return f"{f.id or f.path}|{f.size}|{f.mod_time.timestamp():.3f}"


class Ledger:
    def __init__(self, path):
        self.path = path
        self.files = {}
        try:
            with open(path) as fh:
                self.files = json.load(fh).get("files", {})
        except (OSError, ValueError):
            pass

    def save(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        write_json_atomic(self.path, {"version": 1, "files": self.files}, indent=1)

    def entry(self, key, f: DriveFile):
        return self.files.setdefault(key, {
            "path": f.path, "state": State.NEW.value, "attempts": 0, "job_id": None,
            "drive_output_path": None, "copied": False, "enqueued": False, "error": None})

    def prune(self, live_keys):
        for key in [k for k in self.files if k not in live_keys]:
            del self.files[key]


def is_video(path, layout: DriveLayout):
    parts = path.split("/")
    skipped = {os.path.basename(n.rstrip("/")) for n in (layout.done, layout.output)}
    if any(p in skipped for p in parts[:-1]):
        return False
    return os.path.splitext(parts[-1])[1].lower() in VIDEO_EXTS


def _sanitize(text, limit=300):
    return " ".join(str(text).split())[:limit]


class Watcher:
    def __init__(self, cfg: Config, drive: Rclone, layout: DriveLayout, http: httpx.Client,
                 sleep=None, now=None, stop: Optional[threading.Event] = None):
        self.cfg, self.drive, self.layout, self.http = cfg, drive, layout, http
        self.stop = stop or threading.Event()
        self.sleep = sleep or (lambda s: self.stop.wait(s))
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.ledger = Ledger(os.path.join(cfg.state_dir, "ledger.json"))
        self.staging = os.path.join(cfg.state_dir, "staging")
        self._sizes = {}
        self._reported = None

    def _in_path(self, rel):
        return f"{self.layout.input}/{rel}"

    def _set(self, entry, state, **fields):
        entry.update(state=State(state).value, **fields)
        self.ledger.save()

    def poll_once(self):
        """Process at most one video. True when it finished (so another may be waiting)."""
        try:
            files = [f for f in self.drive.lsjson(self.layout.input) if is_video(f.path, self.layout)]
        except RcloneError as e:
            log.warning("listing the input folder failed: %s", e)
            self._report("error", None, _sanitize(e))
            return False
        keyed = {file_key(f): f for f in files}
        self.ledger.prune(set(keyed))
        prev, self._sizes = self._sizes, {f.path: f.size for f in files}

        pick = None
        for key, f in sorted(keyed.items(), key=lambda kv: self._order(kv[0], kv[1])):
            entry = self.ledger.entry(key, f)
            if entry["state"] in (State.FAILED.value, State.DONE.value):
                continue
            if entry["job_id"] or entry["state"] == State.UPLOADING_CLIPS.value or self._stable(f, prev):
                pick = (f, entry)
                break
        if pick is None:
            self._report_idle()
            return False
        return self._process(*pick)

    def _order(self, key, f):
        entry = self.ledger.files.get(key) or {}
        resumable = bool(entry.get("job_id")) or entry.get("state") == State.UPLOADING_CLIPS.value
        return (not resumable, f.mod_time, f.path)

    def _stable(self, f: DriveFile, prev):
        age = (self.now() - f.mod_time).total_seconds()
        if age < self.cfg.min_age_seconds:
            return False
        return prev.get(f.path, f.size) == f.size

    def _process(self, f: DriveFile, entry):
        self._report("processing", f.name, None)
        try:
            self._advance(f, entry)
        except Retryable as e:
            log.warning("%s: waiting, %s", f.name, e)
            self._report("error", f.name, _sanitize(e))
            return False
        except Exception as e:
            self._fail(f, entry, e)
            return False
        finally:
            shutil.rmtree(self.staging, ignore_errors=True)
        self._report_idle()
        return True

    def _advance(self, f, entry):
        if entry["state"] in (State.NEW.value, State.STABLE.value, State.DOWNLOADING.value) and not entry["job_id"]:
            self._set(entry, State.STABLE)
            self._submit(f, entry)
        if entry["state"] == State.PROCESSING.value:
            self._await_job(f, entry)
        if entry["state"] == State.UPLOADING_CLIPS.value:
            self._publish(f, entry)

    def _submit(self, f, entry):
        self._set(entry, State.DOWNLOADING)
        shutil.rmtree(self.staging, ignore_errors=True)
        os.makedirs(self.staging)
        local = os.path.join(self.staging, f.name)
        self.drive.copyto(self.drive.spec(self._in_path(f.path)), local)
        if os.path.getsize(local) != f.size:
            raise RuntimeError("downloaded size differs from Drive")
        self._checkpoint()
        fields = {"acknowledged": "true"}
        if self.cfg.layout:
            fields["layouts"] = self.cfg.layout
        if self.cfg.target_clips:
            fields["target_clips"] = self.cfg.target_clips
        with open(local, "rb") as fh:
            resp = self._api("POST", "/api/process", data=fields,
                             files={"file": (f.name, fh, "application/octet-stream")},
                             timeout=httpx.Timeout(900.0, connect=10.0))
        job_id = resp.json().get("job_id") if resp.status_code == 200 else None
        if not job_id:
            raise RuntimeError(f"the API refused the video ({resp.status_code})")
        shutil.rmtree(self.staging, ignore_errors=True)
        self._set(entry, State.PROCESSING, job_id=job_id)
        log.info("%s: submitted as job %s", f.name, job_id)

    def _await_job(self, f, entry):
        job_id = entry["job_id"]
        deadline = time.monotonic() + self.cfg.job_timeout_seconds
        while True:
            self._checkpoint()
            try:
                resp = self._api("GET", f"/api/status/{job_id}")
            except Retryable:
                resp = None
            if resp is not None:
                if resp.status_code == 404:
                    self._set(entry, State.NEW, job_id=None)
                    raise RuntimeError("the job disappeared from the API")
                body = resp.json() if resp.status_code == 200 else {}
                status = body.get("status")
                if status == "completed":
                    clips = (body.get("result") or {}).get("clips") or []
                    if not clips:
                        self._set(entry, State.NEW, job_id=None)
                        raise RuntimeError("the job produced no clips")
                    self._set(entry, State.UPLOADING_CLIPS,
                              drive_output_path=f"{self.layout.output}/{output_name(f)}",
                              clips=[c.get("video_url") for c in clips])
                    return
                if status in TERMINAL_FAILURES:
                    self._set(entry, State.NEW, job_id=None)
                    raise RuntimeError(f"the job ended as {status}")
            if time.monotonic() > deadline:
                self._set(entry, State.NEW, job_id=None)
                raise RuntimeError("the job timed out")
            self.sleep(self.cfg.job_poll_seconds)

    def _publish(self, f, entry):
        job_id, dest = entry["job_id"], entry["drive_output_path"]
        if not entry["copied"]:
            job_dir = os.path.join(self.cfg.api_output_dir, job_id)
            names = [os.path.basename(urlparse(u or "").path) for u in entry.get("clips") or []]
            paths = [os.path.join(job_dir, n) for n in names if n]
            paths += sorted(glob.glob(os.path.join(job_dir, "*_metadata.json")))
            missing = [p for p in paths if not os.path.isfile(p)]
            if not paths or missing:
                self._set(entry, State.NEW, job_id=None)
                raise RuntimeError("clip files are gone from the job folder")
            for p in paths:
                self._checkpoint()
                self.drive.copyto(p, self.drive.spec(f"{dest}/{os.path.basename(p)}"))
            self._set(entry, State.UPLOADING_CLIPS, copied=True)
        if not entry["enqueued"]:
            self._checkpoint()
            resp = self._api("POST", "/api/publish-queue/enqueue", json={
                "job_id": job_id,
                "source": {"kind": "drive", "name": f.name, "drive_file_id": f.id or None,
                           "drive_output_path": dest}})
            if resp.status_code != 200:
                raise RuntimeError(f"enqueue refused ({resp.status_code})")
            self._set(entry, State.UPLOADING_CLIPS, enqueued=True)
        self._checkpoint()
        self.drive.moveto(self.drive.spec(self._in_path(f.path)),
                          self.drive.spec(f"{self.layout.done}/{f.path}"))
        self._set(entry, State.DONE, error=None)
        log.info("%s: done", f.name)

    def _fail(self, f, entry, err):
        entry["attempts"] += 1
        entry["error"] = _sanitize(err)
        quarantined = entry["attempts"] >= self.cfg.max_attempts
        if quarantined:
            entry["state"] = State.FAILED.value
            log.error("%s: quarantined after %d failed attempts: %s", f.name, entry["attempts"], entry["error"])
        else:
            log.warning("%s: attempt %d failed: %s", f.name, entry["attempts"], entry["error"])
        self.ledger.save()
        self._report_idle()

    def _checkpoint(self):
        if self.stop.is_set():
            raise Retryable("shutting down")

    def _api(self, method, path, **kw):
        try:
            resp = self.http.request(method, self.cfg.api_base + path, **kw)
        except httpx.TransportError as e:
            raise Retryable(f"API unreachable ({type(e).__name__})")
        if resp.status_code >= 500 or resp.status_code == 429:
            raise Retryable(f"API busy ({resp.status_code})")
        return resp

    def _quarantined(self):
        return sorted(e["path"] for e in self.ledger.files.values() if e["state"] == State.FAILED.value)

    def _report_idle(self):
        bad = self._quarantined()
        err = f"{len(bad)} file(s) quarantined: {', '.join(bad)}"[:300] if bad else None
        self._report("error" if bad else "idle", None, err)

    def _report(self, state, current, error):
        payload = {"state": state, "current": current, "error": error}
        if payload == self._reported:
            return
        try:
            self.http.post(self.cfg.api_base + "/api/publish-queue/drive-status", json=payload, timeout=10.0)
            self._reported = payload
        except Exception as e:
            log.debug("drive-status not delivered: %s", type(e).__name__)

    def run(self, once=False):
        while not self.stop.is_set():
            try:
                progressed = self.poll_once()
            except Exception:
                log.exception("poll failed")
                progressed = False
            if once and not progressed:
                return
            if not progressed:
                self.sleep(self.cfg.poll_seconds)


def main(argv=None, env=None):
    ap = argparse.ArgumentParser(prog="drive_inbox")
    ap.add_argument("--once", action="store_true", help="process what is ready, then exit")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    env = os.environ if env is None else env
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    watcher = Watcher(Config.from_env(env), Rclone.from_env(env), DriveLayout.from_env(env),
                      httpx.Client(timeout=httpx.Timeout(60.0)), stop=stop)
    watcher.run(once=args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
