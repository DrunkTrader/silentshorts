"""``python -m silentshorts.doctor [--json]``: what this machine can run, and where.

Every check returns ``{name, status, detail, fix}`` with status ok, warn, fail
or skip. Heavy imports stay inside the checks and each check runs under its
own try/except, so a broken dependency is one line of the report, never the
end of it. The exit code is 1 only when a core check (python, ffmpeg, ffprobe)
fails. ``run_checks()`` returns the list for other callers, such as the API.

The device rows ask the pipeline's own helpers which device each stage would
use right now; they never re-decide it here.
"""
import argparse
import contextlib
import functools
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile

CORE = ("python", "ffmpeg", "ffprobe")
MIN_FREE_GB = 10
GPU_IMAGE = "Use the GPU image (docker-compose.gpu.yml builds it with GPU=1)"


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


@functools.lru_cache(maxsize=None)
def _gpu():
    """{name, free_mb, torch_cuda} for the first NVIDIA card, or None."""
    torch_cuda = False
    try:
        import torch
        torch_cuda = torch.cuda.is_available()
    except Exception:  # torch absent or broken: nvidia-smi can still answer
        pass
    if torch_cuda:
        free, _total = torch.cuda.mem_get_info()
        return {"name": torch.cuda.get_device_name(0), "free_mb": free // 2**20, "torch_cuda": True}
    if shutil.which("nvidia-smi"):
        out = _run(["nvidia-smi", "--query-gpu=name,memory.free", "--format=csv,noheader,nounits"])
        if out.returncode == 0 and out.stdout.strip():
            name, free = out.stdout.splitlines()[0].rsplit(",", 1)
            return {"name": name.strip(), "free_mb": int(free), "torch_cuda": False}
    return None


def _device(on_gpu, detail, fix):
    """A stage on the CPU is only worth a warning when a card sits idle."""
    if not on_gpu and _gpu():
        return "warn", detail, fix
    if on_gpu and not _gpu():
        return "warn", detail, "No NVIDIA card is visible here: set this stage back to the CPU."
    return "ok", detail, ""


def _tool(name):
    if not shutil.which(name):
        return "fail", f"{name} not found on PATH", ("Install ffmpeg, which ships ffprobe too "
                                                     "(apt install ffmpeg, brew install ffmpeg), or use the Docker image.")
    return "ok", _run([name, "-version"]).stdout.split()[2], ""


def check_python():
    version = ".".join(map(str, sys.version_info[:3]))
    if sys.version_info >= (3, 11):
        return "ok", version, ""
    return "fail", version, "Install Python 3.11 and create the virtualenv with it."


def check_libass():
    if not shutil.which("ffmpeg"):
        return "skip", "needs ffmpeg", ""
    if "--enable-libass" in _run(["ffmpeg", "-version"]).stdout:
        return "ok", "ffmpeg has libass", ""
    return "warn", "ffmpeg has no libass: captions cannot be burned in", \
        "Install an ffmpeg built with libass (the distro package and the Docker image have it)."


def check_nvenc():
    if not shutil.which("ffmpeg"):
        return "skip", "needs ffmpeg", ""
    from silentshorts.render import ffmpeg_utils
    if ffmpeg_utils.nvenc_available():
        return "ok", "h264_nvenc works", ""
    if not _gpu():
        return "skip", "no NVIDIA card: encodes use libx264 on the CPU", ""
    return "warn", "a card is present but ffmpeg cannot encode with h264_nvenc", \
        ("Use an ffmpeg built with NVENC and give the container the video capability "
         "(NVIDIA_DRIVER_CAPABILITIES=compute,video,utility).")


def check_ytdlp():
    if importlib.util.find_spec("yt_dlp") is None:
        return "warn", "not installed: YouTube links will fail, uploads still work", \
            "pip install -r requirements.txt"
    from yt_dlp.version import __version__
    return "ok", __version__, ""


def check_gpu():
    gpu = _gpu()
    if gpu is None:
        return "skip", "none found: CPU only, every stage runs on the CPU", ""
    detail = f"{gpu['name']}, {gpu['free_mb']} MB free"
    if gpu["torch_cuda"] or importlib.util.find_spec("torch") is None:
        return "ok", detail, ""
    return "warn", detail + "; this torch build has no CUDA", \
        GPU_IMAGE + " so scene detection can run on the card."


def check_tinyasr():
    from silentshorts.pipeline import tinyasr, transcribe_backends
    if transcribe_backends.normalize_backend() != "tinyasr":
        return "skip", "off (TRANSCRIBE_BACKEND)", ""
    if not tinyasr.binary():
        return "warn", "not built: whisper transcribes everything", "Run tinyasr-cli/build.sh (needs git and Rust)."
    return "ok", "Hindi, English and Japanese; whisper for the rest", ""


def check_whisper():
    from silentshorts.pipeline import transcribe_backends
    cfg = transcribe_backends.get_whisper_config()
    detail = f"faster-whisper {cfg['model_size']} on {cfg['device']} ({cfg['compute_type']})"
    if transcribe_backends.normalize_backend() == "parakeet":
        detail = "parakeet first (onnxruntime), then " + detail
    fix = "Set WHISPER_DEVICE=cuda to transcribe on the card."
    gpu = _gpu()
    if gpu and not gpu["torch_cuda"]:  # likely the CPU image: no cuBLAS/cuDNN for faster-whisper
        fix = "Install the CUDA libraries (the GPU=1 image has them), then set WHISPER_DEVICE=cuda."
    return _device(cfg["device"] != "cpu", detail, fix)


def check_scenes():
    fix = GPU_IMAGE + " and leave TRANSNETV2_DEVICE=auto."
    if os.environ.get("SCENE_ENGINE", "transnetv2").strip().lower() == "pyscenedetect":
        return _device(False, "PySceneDetect on cpu (SCENE_ENGINE=pyscenedetect)", fix)
    if importlib.util.find_spec("transnetv2_pytorch") is None:
        return _device(False, "PySceneDetect on cpu: transnetv2-pytorch is not installed", fix)
    device = os.environ.get("TRANSNETV2_DEVICE", "auto")
    if device == "auto":  # TransNetV2's own rule: CUDA when torch sees it, else CPU
        gpu = _gpu()
        device = "cuda" if gpu and gpu["torch_cuda"] else "cpu"
    return _device(device != "cpu", f"TransNetV2 on {device}", fix)


def check_encoder():
    from silentshorts.render import ffmpeg_utils
    codec = ffmpeg_utils.video_encode_args()[1]
    mode = os.environ.get("FFMPEG_ENCODER", "x264")
    return _device(codec == "h264_nvenc", f"{codec} (FFMPEG_ENCODER={mode})",
                   "Set FFMPEG_ENCODER=auto; if it already is, see the nvenc row.")


def check_reframe():
    if not shutil.which("ffmpeg"):
        return "skip", "needs ffmpeg", ""
    from silentshorts.render import gpu_render
    # usable() judges a real source, so hand it the plainest one: 8-bit 4:2:0 H.264.
    with tempfile.TemporaryDirectory() as tmp:
        sample = os.path.join(tmp, "sample.mp4")
        _run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=256x256:d=0.2",
              "-c:v", "libx264", "-pix_fmt", "yuv420p", sample])
        on_gpu = gpu_render.usable(sample)
    detail = "osrender on the card (H.264/HEVC 8-bit sources)" if on_gpu else "ffmpeg on the CPU"
    return _device(on_gpu, detail, GPU_IMAGE + " with FFMPEG_ENCODER=auto: it ships osrender.")


def check_cpu():
    from silentshorts.selection import llm_backend
    cap = llm_backend.cpu_thread_cap()
    detail = f"{os.cpu_count() or 1} cores; a local LLM should get {cap} thread(s) (LLM_CPU_FRACTION)"
    if not llm_backend.active():
        return "ok", detail, ""
    return "ok", detail, (f"Ollama takes no thread count over /v1: put PARAMETER num_thread {cap} "
                          "in the model's Modelfile, or cap the Ollama service's CPU.")


def check_disk():
    where = "output" if os.path.isdir("output") else "."
    free_gb = shutil.disk_usage(where).free / 2**30
    detail = f"{free_gb:.1f} GB free in {'output/' if where == 'output' else 'the current folder'}"
    if free_gb < MIN_FREE_GB:
        return "warn", detail, f"Free some space: a long source and its clips can take several GB (aim for {MIN_FREE_GB} GB)."
    return "ok", detail, ""


def check_gemini():
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return "ok", "set", ""
    from silentshorts.selection import llm_backend
    if llm_backend.active():
        return "warn", "unset; the local LLM picks moments, but layout picking and silent videos need Gemini", \
            "Add GEMINI_API_KEY to .env for those two."
    return "warn", "unset", \
        "Add GEMINI_API_KEY to .env, send the key from the dashboard, or set LLM_BASE_URL for a local LLM."


def _keys(*names, what):
    if all(os.environ.get(n, "").strip() for n in names):
        return "ok", "set", ""
    return "skip", "unset", f"Set {' and '.join(names)} in .env to turn on {what}."


def _per_request(header):
    return "skip", f"sent per request by the dashboard ({header}), nothing to set here", ""


def check_youtube_oauth():
    from silentshorts.integrations import youtube_upload
    if os.path.isfile(youtube_upload.token_path()):
        return "ok", "signed in", ""
    return "skip", "not signed in", "Sign in once to upload to YouTube: see docs/youtube-upload.md."


CHECKS = [
    ("python", check_python),
    ("ffmpeg", lambda: _tool("ffmpeg")),
    ("ffprobe", lambda: _tool("ffprobe")),
    ("libass", check_libass),
    ("nvenc", check_nvenc),
    ("yt-dlp", check_ytdlp),
    ("gpu", check_gpu),
    ("tinyasr", check_tinyasr),
    ("device: whisper", check_whisper),
    ("device: scenes", check_scenes),
    ("device: encoder", check_encoder),
    ("device: reframe", check_reframe),
    ("cpu", check_cpu),
    ("disk", check_disk),
    ("gemini key", check_gemini),
    ("twitch keys", lambda: _keys("TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", what="Twitch viewer-clip scoring")),
    ("elevenlabs key", lambda: _per_request("X-ElevenLabs-Key")),
    ("fal key", lambda: _per_request("X-Fal-Key")),
    ("youtube oauth", check_youtube_oauth),
]


def _row(name, status, detail, fix):
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def run_checks():
    """Every check as a list of {name, status, detail, fix} dicts."""
    _gpu.cache_clear()  # free VRAM changes between calls
    rows = []
    # Pipeline helpers print progress lines; keep stdout clean for --json.
    with contextlib.redirect_stdout(sys.stderr):
        for name, check in CHECKS:
            try:
                rows.append(_row(name, *check()))
            except Exception as e:
                rows.append(_row(name, "fail", f"check crashed: {type(e).__name__}: {e}", ""))
        try:
            from silentshorts import features
            for name, on in features.status().items():
                rows.append(_row(f"feature: {name}", "ok" if on else "skip", "on" if on else "off",
                                 "" if on else f"FEATURE_{name.upper()}=1 turns it on."))
        except Exception as e:
            rows.append(_row("features", "fail", f"check crashed: {type(e).__name__}: {e}", ""))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m silentshorts.doctor", description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the checks as JSON")
    as_json = parser.parse_args(argv).json
    rows = run_checks()
    if as_json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"{r['status']:<5} {r['name']:<26} {r['detail']}")
            if r["fix"]:
                print(f"{'':33}fix: {r['fix']}")
    return 1 if any(r["name"] in CORE and r["status"] == "fail" for r in rows) else 0


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv
        load_dotenv()  # the app reads .env the same way; variables already set win
    except ImportError:
        pass
    sys.exit(main())
