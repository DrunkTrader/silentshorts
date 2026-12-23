"""Background music under a clip.

The music is the LAST layer of a clip: ``music_<ms>_<file>`` next to ``<file>``, the
same picture (stream copy) with the voice of ``<file>`` and a library track mixed
under it. Every edit works on the file underneath and the layer is made again from
it, so the music never piles up and its volume can change any number of times.

``volume`` is a percentage of the clip's own loudness: tracks are measured when they
join the library (``gain_db`` brings them to the -14 LUFS clips are delivered at), so
10 means the same for a quiet song and a loud one.
"""
import json
import os
import re
import shutil
import subprocess
import time

LUFS = -14.0            # ffmpeg_utils.LOUDNORM_FILTER
DEFAULT_VOLUME = 10
MAX_VOLUME = 100
FADE_IN, FADE_OUT = 0.5, 1.5
ENV = "CLIP_MUSIC"      # the job's choice: {"id", "name", "volume", "gain_db", "path"}
_LAYER = re.compile(r"^music_\d{13}_(.+)$")
_ANYWHERE = re.compile(r"(?:^|_)music_\d{13}_")


class MusicError(ValueError):
    """A choice or a file that cannot be used; the message is for the user."""


def volume(raw) -> float:
    """A percentage from a form, a chat or JSON; the default when empty."""
    if raw in (None, ""):
        return DEFAULT_VOLUME
    try:
        value = float(str(raw).strip().rstrip("%"))
    except ValueError:
        value = -1
    if isinstance(raw, bool) or not 1 <= value <= MAX_VOLUME:   # also refuses NaN
        raise MusicError(f"The music volume is a percentage from 1 to {MAX_VOLUME}.")
    return round(value, 1)


# --- the layer ---------------------------------------------------------------------
def under(output_dir, filename):
    """The file below the music layer; the name unchanged when there is none, or when
    that file is gone (a pruned job keeps only what it serves)."""
    m = _LAYER.match(filename or "")
    return m.group(1) if m and os.path.exists(os.path.join(output_dir, m.group(1))) else filename


def is_mixed(filename) -> bool:
    """Whether a file carries music, below other layers included."""
    return bool(_ANYWHERE.search(filename or ""))


def _probe(path):
    """(duration, has_video, has_audio); MusicError when ffprobe cannot read it."""
    try:
        res = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                              "-show_format", path], capture_output=True, timeout=60)
        data = json.loads(res.stdout or b"{}")
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        raise MusicError("This file could not be read.") from None
    kinds = {s.get("codec_type") for s in data.get("streams") or []}
    return duration, "video" in kinds, "audio" in kinds


def _ffmpeg(args, timeout=900):
    """Run ffmpeg and return its messages; RuntimeError with their end when it fails."""
    res = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-y", *args], stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, timeout=timeout)
    said = (res.stderr or b"").decode("utf-8", "replace")
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {said[-400:]}")
    return said


def mix(video_path, track_path, out_path, percent, gain_db=0.0):
    """``video_path`` with the track under its sound, looped to its length."""
    duration, _video, voice = _probe(video_path)
    level = percent / 100 * 10 ** (gain_db / 20)
    same = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    out_at = max(0.0, duration - FADE_OUT)
    graph = (f"[1:a]{same},volume={level:.5f},afade=t=in:d={FADE_IN},"
             f"afade=t=out:st={out_at:.3f}:d={FADE_OUT}[m]")
    if voice:
        # normalize=0: amix would turn the voice down to make room. No loudnorm: it
        # would lift the music in every pause. The limiter only meets loud mixes.
        graph += (f";[0:a]{same},apad[v];[v][m]amix=inputs=2:duration=longest:normalize=0,"
                  "alimiter=limit=0.9:level=false[a]")
    tmp = f"{out_path}.part.mp4"
    try:
        _ffmpeg(["-i", video_path, "-stream_loop", "-1", "-i", track_path, "-filter_complex", graph,
                 "-map", "0:v", "-map", "[a]" if voice else "[m]", "-t", f"{duration:.3f}",
                 "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", tmp])
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def keep_copy(output_dir, choice):
    """The job's own copy of the track, so a later edit still has it when the library
    no longer does. None when it is in neither place."""
    own = os.path.join(output_dir, f"track_{choice['id']}.m4a")
    if not os.path.exists(own):
        if not os.path.exists(choice.get("path") or ""):
            return None
        shutil.copyfile(choice["path"], f"{own}.part")
        os.replace(f"{own}.part", own)
    return own


def record(choice) -> dict:
    """What a clip keeps about its music."""
    return {k: choice.get(k) for k in ("id", "name", "volume", "gain_db")}


def add_layer(output_dir, filename, choice) -> str:
    """Make the music version of ``filename`` and return its name."""
    base = under(output_dir, filename)
    if is_mixed(base):
        raise MusicError("The version of this clip without music is no longer on the server.")
    track = keep_copy(output_dir, choice)
    if track is None:
        raise MusicError("That track is no longer in the music library.")
    name = f"music_{int(time.time() * 1000)}_{base}"
    mix(os.path.join(output_dir, base), track, os.path.join(output_dir, name),
        choice["volume"], choice.get("gain_db") or 0.0)
    return name


def for_job(output_dir, filename):
    """The pipeline's last step: (file to serve, record), or (filename, None) when the
    job has no music or it cannot be added. A clip without music beats no clip."""
    raw = os.environ.get(ENV)
    if not raw:
        return filename, None
    try:
        choice = json.loads(raw)
        return add_layer(output_dir, filename, choice), record(choice)
    except Exception as e:
        print(f"   ⚠️ Background music skipped: {str(e)[:300]}")
        return filename, None


# --- a track for the library -----------------------------------------------------------
def prepare(src, dst, max_seconds) -> dict:
    """Turn any audio or video file into a library track at ``dst`` (its sound, AAC, at
    most ``max_seconds``) and measure it. MusicError when there is nothing to hear."""
    duration, _video, audio = _probe(src)
    if not audio:
        raise MusicError("There is no sound in this file.")
    try:
        said = _ffmpeg(["-i", src, "-map", "0:a:0", "-vn", "-t", f"{max_seconds:g}", "-af",
                        "aresample=48000,aformat=channel_layouts=stereo,ebur128=framelog=quiet",
                        "-map_metadata", "-1", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                        "-f", "ipod", dst])
    except (RuntimeError, OSError, subprocess.SubprocessError):
        raise MusicError("This file could not be read as audio.") from None
    found = re.findall(r"I:\s+(-?[\d.]+) LUFS", said)
    loudness = float(found[-1]) if found else -70.0
    if loudness <= -69:
        raise MusicError("There is only silence in this file.")
    duration = _probe(dst)[0]
    if duration < 1:
        raise MusicError("This track is shorter than a second.")
    return {"duration": round(duration, 1), "gain_db": round(min(20.0, LUFS - loudness), 2)}
