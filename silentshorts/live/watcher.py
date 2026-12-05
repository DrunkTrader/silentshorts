"""Live mode: watch OBS during a stream and turn each moment into a job.

The OBS mic meter, Enter on this console (the hotkey) and, with TWITCH_CHANNEL
set, Twitch chat feed ``triggers.Triggers``. At ``moment.t + moment.after`` the
watcher saves the OBS replay buffer, copies the new replay from OBS_REPLAY_DIR
into output/live_raw/ (kept LIVE_RAW_DAYS, default 7) and POSTs it to the local
API's /api/process like an upload.

Off unless the ``live_obs`` feature is on. A separate process: the API and the
pipeline never import this package. Secrets (OBS_PASSWORD,
SILENTSHORTS_API_KEY) come only from the environment and are never logged.
"""
import json
import logging
import os
import queue
import random
import shutil
import socket
import subprocess
import sys
import threading
import time

from silentshorts import features
from silentshorts.live.obs_client import Obs
from silentshorts.live.triggers import Triggers

log = logging.getLogger("silentshorts.live")

RAW_DIR = os.path.join("output", "live_raw")  # cwd-relative, like the API's output/
MIN_FREE_GB = 5
SPEECH_GATE_DB = -45.0
REPLAY_HINT = ("OBS keeps only 20 s of replay by default: set Settings > Output > "
               "Replay Buffer > Maximum Replay Time to at least 60 s.")


def low_disk_banner(gb):
    bar = "!" * 64
    return (f"\n{bar}\n  LIVE MODE: only {gb:.1f} GB free, it needs {MIN_FREE_GB} GB.\n"
            f"  Free some disk space. No replay is saved until then.\n{bar}")


def free_gb(*paths):
    return min(shutil.disk_usage(p).free for p in paths) / 1024 ** 3


def pick_mic(inputs, wanted=None):
    """The mic input's name: OBS_MIC_INPUT when set, else the first audio-capture input."""
    if wanted:
        return wanted if any(i["name"] == wanted for i in inputs) else None
    return next((i["name"] for i in inputs if i["kind"].endswith("_input_capture")), None)


def prune_raw(raw_dir, days, now=None):
    """Delete files in raw_dir older than days; return their names."""
    cutoff = (time.time() if now is None else now) - days * 86400
    gone = []
    for e in os.scandir(raw_dir):
        if e.is_file() and e.stat().st_mtime < cutoff:
            os.remove(e.path)
            gone.append(e.name)
    return gone


def wait_for_replay(replay_dir, before, sleep=time.sleep, timeout=30.0, step=0.5):
    """The file that appeared in replay_dir since the listing ``before``, once
    its size stops changing; None after timeout.

    A diff of listings, not the newest file: a recording in the same folder
    keeps growing and would otherwise win."""
    last = None
    for _ in range(int(timeout / step)):
        new = [os.path.join(replay_dir, n) for n in set(os.listdir(replay_dir)) - before]
        new = [p for p in new if os.path.isfile(p)]
        if new:
            path = max(new, key=os.path.getmtime)
            cur = (path, os.path.getsize(path))
            if cur[1] and cur == last:
                return path
            last = cur
        sleep(step)
    return None


def submit_clip(path):
    """POST a clip to the local API the way an upload does: (status, json body)."""
    import httpx
    base = (os.environ.get("SILENTSHORTS_API_BASE")
            or f"http://127.0.0.1:{os.environ.get('PORT', '8000')}")
    key = os.environ.get("SILENTSHORTS_API_KEY")
    with open(path, "rb") as f:
        r = httpx.post(f"{base.rstrip('/')}/api/process",
                       headers={"X-API-Key": key} if key else {},
                       data={"acknowledged": "true", "target_clips": "1"},  # one moment, one clip
                       files={"file": (os.path.basename(path), f)}, timeout=300)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


def keep_awake():
    """Best effort: keep the machine from sleeping mid-stream, until this process exits."""
    pid = str(os.getpid())
    try:
        if sys.platform == "win32":
            import ctypes
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x1 | 0x2)
        elif sys.platform == "darwin":
            subprocess.Popen(["caffeinate", "-dims", "-w", pid])
        else:
            subprocess.Popen(["systemd-inhibit", "--what=idle:sleep", "--who=SilentShorts",
                              "--why=live clipping", "tail", f"--pid={pid}", "-f", "/dev/null"])
    except Exception as e:
        log.warning("could not keep the machine awake (%s): turn its sleep timer off", e)


def read_hotkeys(push):
    """Enter on this console = the hotkey. Ends with the input (no console, no hotkey)."""
    for _ in sys.stdin:
        push()


def read_twitch_chat(channel, push):
    """Anonymous, read-only Twitch chat (a justinfan nick needs no account): push(text) per message."""
    with socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=600) as s:
        s.sendall(f"NICK justinfan{random.randint(10000, 99999)}\r\n"
                  f"JOIN #{channel.lower().lstrip('#')}\r\n".encode())
        buf = b""
        while data := s.recv(4096):
            *lines, buf = (buf + data).split(b"\r\n")
            for line in lines:
                if line.startswith(b"PING"):
                    s.sendall(b"PONG" + line[4:] + b"\r\n")
                elif b" PRIVMSG #" in line:
                    push(line.split(b" :", 1)[1].decode("utf-8", "replace"))


def _forever(fn, *args):
    while True:
        try:
            fn(*args)
        except Exception as e:
            log.warning("%s stopped (%s: %s), retrying in 10 s", fn.__name__, type(e).__name__, e)
        time.sleep(10)


class Watcher:
    """Events in, moments out, replays saved and submitted.

    Sources on other threads only put timestamped events on a queue; ``step``
    feeds them to the triggers in order and handles the moments that are due,
    so a moment is saved at its own ``t + after`` whatever else is happening."""

    def __init__(self, obs, replay_dir, raw_dir=RAW_DIR, mic=None, days=7.0,
                 triggers=None, submit=submit_clip, clock=time.monotonic, sleep=time.sleep):
        self.obs = obs
        self.replay_dir = replay_dir
        self.raw_dir = raw_dir
        self.mic = mic
        self.days = days
        self.triggers = triggers or Triggers()
        self.submit = submit
        self.clock = clock
        self.sleep = sleep
        self.gate = float(os.environ.get("LIVE_SPEECH_GATE_DB") or SPEECH_GATE_DB)
        self.events = queue.Queue()
        self.pending = []
        self.start = clock()
        self._logged = 0

    def now(self):
        return self.clock() - self.start

    def on_volume(self, name, db):
        if name == self.mic:
            # shortcut: speech = mic over a gate, so game audio bleeding into an
            # open mic counts as speech; add a voice detector if that misfires.
            self.events.put(("mic_level", self.now(), db, db > self.gate))

    def on_chat(self, text):
        self.events.put(("chat_message", self.now(), text))

    def on_hotkey(self):
        self.events.put(("hotkey", self.now()))

    def step(self):
        while not self.events.empty():
            kind, *args = self.events.get_nowait()
            self.pending += getattr(self.triggers, kind)(*args)
        self._write_log()
        now = self.now()
        for m in [m for m in self.pending if m.t + m.after <= now]:
            self.pending.remove(m)
            self.handle(m)

    def handle(self, m):
        """Save, keep and submit the replay for moment m. A lost clip is logged, not
        raised; only OBS errors escape, and the loop reconnects on those."""
        what = f"{'+'.join(m.kinds)} moment at {m.t:.0f}s"
        try:
            gb = free_gb(self.raw_dir, self.replay_dir)
            before = set(os.listdir(self.replay_dir))
        except OSError as e:
            log.error("%s lost: %s", what, e)
            return
        if gb < MIN_FREE_GB:
            log.error("%s skipped:%s", what, low_disk_banner(gb))
            return
        if self.obs.ensure_replay_buffer_on():
            log.error("%s lost: the replay buffer was off and is empty now", what)
            return
        self.obs.save_replay_buffer()
        try:
            src = wait_for_replay(self.replay_dir, before, self.sleep)
            if src:
                dest = os.path.join(self.raw_dir, os.path.basename(src))
                shutil.copy2(src, dest)
                prune_raw(self.raw_dir, self.days)
        except OSError as e:
            log.error("%s lost: %s", what, e)
            return
        if not src:
            log.error("%s lost: no new replay in OBS_REPLAY_DIR within 30 s; is it the "
                      "folder OBS saves replays in?", what)
            return
        try:
            status, body = self.submit(dest)
        except Exception as e:
            log.error("%s kept in %s but not submitted (%s: %s): is the API running?",
                      what, dest, type(e).__name__, e)
            return
        if status == 200:
            log.info("%s (score %d) queued as job %s", what, m.score, body.get("job_id"))
        else:
            log.error("%s kept in %s; the API refused it: %s %s",
                      what, dest, status, body.get("detail"))

    def _write_log(self):
        new = self.triggers.log[self._logged:]
        if not new:
            return
        self._logged += len(new)
        lines = [json.dumps(entry) for entry in new]
        for line in lines:
            log.info("trigger %s", line)
        try:
            with open(os.path.join(self.raw_dir, "triggers.jsonl"), "a") as f:
                f.write("".join(line + "\n" for line in lines))
        except OSError as e:
            log.warning("could not write triggers.jsonl: %s", e)


def run():
    """python -m silentshorts.live: refuse unless enabled and ready, then watch until Ctrl+C."""
    if not features.enabled("live_obs"):
        raise SystemExit("Live mode is off. Turn it on with ENABLED_FEATURES=live_obs.")
    replay_dir = os.environ.get("OBS_REPLAY_DIR") or ""
    if not os.path.isdir(replay_dir):
        raise SystemExit("Set OBS_REPLAY_DIR to the folder OBS saves replays in "
                         "(Settings > Output > Recording Path).")
    os.makedirs(RAW_DIR, exist_ok=True)
    gb = free_gb(RAW_DIR, replay_dir)
    if gb < MIN_FREE_GB:
        raise SystemExit(low_disk_banner(gb))
    days = float(os.environ.get("LIVE_RAW_DAYS") or 7)
    prune_raw(RAW_DIR, days)

    try:
        obs = Obs.from_env()
    except Exception as e:  # obsws-python missing lands here too
        raise SystemExit(f"Cannot reach OBS ({type(e).__name__}: {e}). "
                         "Run python -m silentshorts.live --doctor.")
    try:
        obs.ensure_replay_buffer_on()
    except Exception as e:
        obs.close()
        raise SystemExit(f"OBS would not start its replay buffer ({type(e).__name__}): "
                         "enable it in Settings > Output > Replay Buffer.")
    mic = pick_mic(obs.list_inputs(), os.environ.get("OBS_MIC_INPUT"))
    if not mic:
        log.warning("no microphone input in OBS: shouts are off (set OBS_MIC_INPUT to its name)")
    w = Watcher(obs, replay_dir, RAW_DIR, mic=mic, days=days)
    obs.subscribe_volume(w.on_volume)
    keep_awake()
    threading.Thread(target=read_hotkeys, args=(w.on_hotkey,), daemon=True).start()
    channel = os.environ.get("TWITCH_CHANNEL")
    if channel:
        threading.Thread(target=_forever, args=(read_twitch_chat, channel, w.on_chat),
                         daemon=True).start()
    log.info("watching OBS (mic: %s, chat: %s). Press Enter to clip the last 50 s. %s",
             mic or "none", channel or "off", REPLAY_HINT)

    next_check = 0.0
    try:
        while True:
            try:
                if w.obs is None:
                    w.obs = Obs.from_env()
                    w.obs.subscribe_volume(w.on_volume)
                    log.info("reconnected to OBS")
                w.step()
                if time.monotonic() >= next_check:  # also the health check: raises once OBS is gone
                    next_check = time.monotonic() + 10
                    w.obs.ensure_replay_buffer_on()
            except Exception as e:
                log.error("OBS: %s: %s; reconnecting in 5 s", type(e).__name__, e)
                if w.obs:
                    w.obs.close()
                w.obs = None
                time.sleep(5)
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        if w.obs:
            w.obs.close()


def doctor(connect=Obs.from_env):
    """Print what live mode sees, in plain words; 0 when ready. Changes nothing in OBS."""
    problems = 0

    def say(good, text):
        nonlocal problems
        problems += not good
        print(("ok   " if good else "FIX  ") + text)

    on = features.enabled("live_obs")
    say(on, "live mode is on" if on else "live mode is off: set ENABLED_FEATURES=live_obs")
    replay_dir = os.environ.get("OBS_REPLAY_DIR") or ""
    readable = os.path.isdir(replay_dir) and os.access(replay_dir, os.R_OK)
    say(readable, f"replay folder {replay_dir} is readable" if readable else
        "replay folder: set OBS_REPLAY_DIR to a folder OBS saves replays in, readable by you")
    gb = free_gb(RAW_DIR if os.path.isdir(RAW_DIR) else ".")
    say(gb >= MIN_FREE_GB, f"{gb:.1f} GB free (needs {MIN_FREE_GB} GB)")
    say(True, "API key is set" if os.environ.get("SILENTSHORTS_API_KEY")
        else "API key is not set (fine for self-host; Cloud needs SILENTSHORTS_API_KEY)")
    try:
        obs = connect()
    except Exception as e:
        say(False, f"cannot reach OBS ({type(e).__name__}: {e}). In OBS: Tools > WebSocket "
                   "Server Settings, enable it; set OBS_HOST, OBS_PORT and OBS_PASSWORD")
        return 1
    try:
        say(True, "connected to OBS")
        mic = pick_mic(obs.list_inputs(), os.environ.get("OBS_MIC_INPUT"))
        say(bool(mic), f"microphone found: {mic}" if mic else
            "no microphone input found: set OBS_MIC_INPUT to its name in OBS")
        try:
            active = obs.replay_buffer_active()
            say(active, "replay buffer is on" if active else
                "replay buffer is off: the watcher turns it on, or start it in OBS")
        except Exception:
            say(False, "replay buffer is not enabled: Settings > Output > Replay Buffer")
        print("note " + REPLAY_HINT)
    finally:
        obs.close()
    return 1 if problems else 0
