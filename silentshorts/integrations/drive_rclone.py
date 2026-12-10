"""Thin wrapper over the `rclone` binary for the Drive pipeline.

rclone keeps its own config and tokens on the machine. This module only builds
command lines and parses `lsjson`; it never reads or prints that config.
"""
import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional, Sequence

NOT_FOUND = 3  # rclone exit code: directory not found


class RcloneError(RuntimeError):
    pass


Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess"]


def subprocess_runner(argv):
    return subprocess.run(list(argv), capture_output=True, text=True)


@dataclass(frozen=True)
class DriveLayout:
    input: str = "input_silentshorts"
    output: str = "output_silentshorts"
    done: str = "done_silentshorts"

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(env.get("DRIVE_INPUT") or cls.input,
                   env.get("DRIVE_OUTPUT") or cls.output,
                   env.get("DRIVE_DONE") or cls.done)


@dataclass(frozen=True)
class DriveFile:
    path: str
    id: str
    size: int
    mod_time: datetime

    @property
    def name(self):
        return self.path.rsplit("/", 1)[-1]


def parse_mod_time(text):
    """rclone prints nanoseconds; datetime holds microseconds."""
    text = (text or "").replace("Z", "+00:00")
    head, sep, tail = text.partition(".")
    if sep:
        frac = ""
        rest = tail
        while rest and rest[0].isdigit():
            frac, rest = frac + rest[0], rest[1:]
        text = f"{head}.{frac[:6].ljust(6, '0')}{rest}"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.fromtimestamp(0, timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class Rclone:
    def __init__(self, remote="gdrive", binary="rclone", runner: Optional[Runner] = None):
        self.remote = remote
        self.binary = binary
        self.runner = runner or subprocess_runner

    @classmethod
    def from_env(cls, env=None, runner=None):
        env = os.environ if env is None else env
        return cls(env.get("DRIVE_REMOTE") or "gdrive", env.get("RCLONE_BIN") or "rclone", runner)

    def spec(self, path):
        return f"{self.remote}:{path}"

    def _run(self, *args, ok=(0,)):
        proc = self.runner([self.binary, *args])
        if proc.returncode not in ok:
            detail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
            raise RcloneError(f"rclone {args[0]} failed ({proc.returncode}): {detail[0][:300]}")
        return proc

    def lsjson(self, path):
        """Files (not directories) under `path`, recursively; [] when the folder does not exist."""
        proc = self._run("lsjson", self.spec(path), "-R", "--files-only", "--no-mimetype",
                         ok=(0, NOT_FOUND))
        if proc.returncode == NOT_FOUND:
            return []
        files = []
        for row in json.loads(proc.stdout or "[]"):
            files.append(DriveFile(path=row["Path"], id=row.get("ID") or "",
                                   size=int(row.get("Size", 0)),
                                   mod_time=parse_mod_time(row.get("ModTime"))))
        return files

    def copyto(self, src, dst):
        self._run("copyto", src, dst)

    def moveto(self, src, dst):
        self._run("moveto", src, dst)

    def copy(self, src, dst):
        self._run("copy", src, dst)


def fetch_clip(drive_output_path, dest_dir, name=None, drive: Optional[Rclone] = None):
    """Download one clip from Drive into `dest_dir` and return its local path.

    `drive_output_path` is the remote-relative path of the clip file, or of the
    clip's folder (the enqueue `source.drive_output_path`) together with `name`.
    """
    drive = drive or Rclone.from_env()
    remote_path = f"{drive_output_path.rstrip('/')}/{name}" if name else drive_output_path
    os.makedirs(dest_dir, exist_ok=True)
    local = os.path.join(dest_dir, remote_path.rsplit("/", 1)[-1])
    drive.copyto(drive.spec(remote_path), local)
    if not os.path.isfile(local):
        raise RcloneError("clip not found on Drive")
    return local
