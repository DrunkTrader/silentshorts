"""TinyASR, Telegram's small speech recognizer: the default for Hindi, English and Japanese.

The recognizer is a command line program (``tinyasr-cli/``, built with ``tinyasr-cli/build.sh``) and its model files
are fetched once from the same commit of TinyASR. ``Unavailable`` means that Whisper has to do the job.

Audio is recognized in short pieces, never as one file: given a long recording TinyASR silently leaves out up to a
minute of speech at a time (dkaraush/tinyasr#91). Letting a piece hear some audio of its neighbours was tried: it lost
more words again.
"""
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request

from silentshorts.paths import PROJECT_ROOT
from silentshorts.render import japanese

RATE = 16000
COMMIT = "c2e03f26442ab2e4b9e14c3919a85eede2f86d84"   # the one tinyasr-cli/build.sh builds
SHA256 = {
    "hi-mr-ur.tzf": "5f537351717b1770462a9d5b5c073e02a8f861b7610afcf517f7b7127cff3840",
    "en-ru-uk.tzf": "5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53",
    "ja.tzf": "a45ae9ceefd835f445129186d305162ee40a2c7603b2c8bd762e4a51cbb303d7",
    "silero_vad.onnx": "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13",
    "tinylid.bin": "3c5a84e8ef21c8245f07a9fe1f3ea2c0bf1366b2a2db7ecc26668d491ecf8e79",
}
PACKS = {"hi": "hi-mr-ur.tzf", "en": "en-ru-uk.tzf", "ja": "ja.tzf"}
PIECE = {"hi": 8.0, "en": 14.0, "ja": 8.0}   # longest piece, seconds
SENTENCE_END = re.compile("[.?!。？！]$")
SEGMENT_SECONDS = 30.0
FRAME = RATE // 50


class Unavailable(Exception):
    """TinyASR cannot transcribe this; the message says why."""


def binary():
    """The path of the recognizer, or None when it is not built."""
    name = "silentshorts-tinyasr" + (".exe" if os.name == "nt" else "")
    built = os.path.join(PROJECT_ROOT, "tinyasr-cli", "target", "release", name)
    return shutil.which(name) or (built if os.path.isfile(built) else None)


def model_dir():
    home = os.environ.get("HF_HOME") or os.path.join(os.path.expanduser("~"), ".cache", "huggingface")
    return os.path.join(home, "tinyasr-" + COMMIT[:12])


def model(name):
    """The path of a model file, fetched on first use."""
    path = os.path.join(model_dir(), name)
    if os.path.isfile(path):
        return path
    os.makedirs(model_dir(), exist_ok=True)
    print(f"🎙️ [ASR] downloading the TinyASR file {name}", flush=True)
    with urllib.request.urlopen(
            f"https://raw.githubusercontent.com/dkaraush/tinyasr/{COMMIT}/models/{name}.gz", timeout=60) as r:
        packed = r.read()
    if hashlib.sha256(packed).hexdigest() != SHA256[name]:
        raise Unavailable(f"the TinyASR file {name} is not the expected one")
    fd, tmp = tempfile.mkstemp(dir=model_dir())
    with os.fdopen(fd, "wb") as f:
        f.write(gzip.decompress(packed))
    os.replace(tmp, path)   # two jobs may fetch it at once
    return path


def levels(samples):
    """Loudness (dB) of every 20 ms of int16 samples, smoothed over 0.2 s."""
    import numpy as np
    n = len(samples) // FRAME
    out = np.empty(n, np.float32)
    for a in range(0, n, 3000):   # a minute at a time: the audio can be hours long
        b = min(a + 3000, n)
        x = np.asarray(samples[a * FRAME:b * FRAME], np.float32).reshape(-1, FRAME)
        out[a:b] = np.sqrt((x ** 2).mean(1))
    out = np.log10(out + 0.03)
    return np.convolve(out, np.ones(10) / 10, "same") if n > 10 else out


def cuts(level, longest):
    """``[(from, to)]`` in frames, end to end, each cut at the quietest spot of the piece's last 60%."""
    import numpy as np
    size, out, start = int(longest * RATE / FRAME), [], 0
    while len(level) - start > size:
        lo = start + size * 2 // 5
        cut = lo + int(np.argmin(level[lo:start + size]))
        out.append((start, cut))
        start = cut
    return out + [(start, len(level))]


def _threads():
    return str(min(4, os.cpu_count() or 1))


def detect(audio):
    """``{language: probability}`` of the first speech, most likely first; empty without speech."""
    out = subprocess.run([binary(), "lang", model("tinylid.bin"), model("silero_vad.onnx"), audio, _threads()],
                         stdout=subprocess.PIPE, check=True, timeout=300).stdout
    return json.loads(out)


def words(audio, language, progress=lambda seconds: None):
    """``[{"word", "start", "end"}]`` of a raw 16 kHz s16le file. A word that starts with a space is a new one."""
    import numpy as np
    if os.path.getsize(audio) < 2 * FRAME:
        return []
    samples = np.memmap(audio, np.int16, "r")
    pieces = [(a * FRAME, b * FRAME) for a, b in cuts(levels(samples), PIECE[language])]
    out = []
    with tempfile.TemporaryFile("w+") as todo:
        todo.writelines(f"{a} {b}\n" for a, b in pieces)
        todo.seek(0)
        with subprocess.Popen([binary(), "words", model(PACKS[language]), model("silero_vad.onnx"), audio, language,
                               _threads()], stdin=todo, stdout=subprocess.PIPE, text=True, encoding="utf-8") as p:
            for (_a, b), line in zip(pieces, p.stdout):
                heard = [{"word": ("" if w["j"] else " ") + w["w"], "start": w["s"], "end": w["e"]}
                         for w in json.loads(line)]
                if out and heard and heard[0]["start"] - out[-1]["end"] < 0.35:
                    # TinyASR ends every piece with a full stop; without a pause the sentence goes on.
                    out[-1]["word"] = re.sub(r"(?<=[^\s.…。])[.…。]+$", "", out[-1]["word"])
                out += heard
                progress(b / RATE)
    if p.returncode:
        raise Unavailable(f"the recognizer stopped with exit code {p.returncode}")
    return japanese.phrases(out) if language == "ja" else out


def segments(spoken):
    """The words as sentences: a segment ends at a sentence end or a pause."""
    out = []
    for w in spoken:
        last = out[-1]["words"] if out else None
        if (last and not SENTENCE_END.search(last[-1]["word"]) and w["start"] - last[-1]["end"] < 0.8
                and w["end"] - last[0]["start"] < SEGMENT_SECONDS):
            last.append(w)
        else:
            out.append({"words": [w]})
    return [{"start": s["words"][0]["start"], "end": s["words"][-1]["end"],
             "text": japanese.join([w["word"].strip() for w in s["words"]]), "words": s["words"]} for s in out]
