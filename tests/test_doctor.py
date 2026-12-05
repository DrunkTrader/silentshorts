"""``python -m silentshorts.doctor``: the report a self-hoster runs first.

Pins what its readers rely on: secrets never printed, one broken check never
hides the rest, the exit code tracks only the core tools, and a GPU that sits
idle while a stage runs on the CPU is called out with the setting to change.
"""
import json
import shutil
import sys
import types

import pytest

from silentshorts import doctor
from silentshorts.render import ffmpeg_utils

STATUSES = {"ok", "warn", "fail", "skip"}


@pytest.fixture(autouse=True)
def no_nvenc_probe(monkeypatch):
    """No real ffmpeg NVENC probe, and no cached verdict leaking between tests."""
    monkeypatch.setattr(ffmpeg_utils, "_probe_nvenc", lambda: False)
    monkeypatch.delenv("FFMPEG_ENCODER", raising=False)
    ffmpeg_utils.reset_encoder_cache()
    yield
    ffmpeg_utils.reset_encoder_cache()


def _rows():
    return {r["name"]: r for r in doctor.run_checks()}


def test_rows_have_the_documented_shape():
    rows = doctor.run_checks()
    assert rows
    for r in rows:
        assert set(r) == {"name", "status", "detail", "fix"}
        assert r["status"] in STATUSES


def test_gemini_key_is_reported_but_never_printed(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "sk-SENTINEL-0123456789")
    doctor.main([])
    text = capsys.readouterr()
    doctor.main(["--json"])
    as_json = capsys.readouterr()
    for out in (text.out, text.err, as_json.out, as_json.err):
        assert "SENTINEL" not in out
    rows = {r["name"]: r for r in json.loads(as_json.out)}  # stdout is pure JSON
    assert rows["gemini key"]["status"] == "ok" and rows["gemini key"]["detail"] == "set"


def test_a_crashing_check_is_one_row_and_the_rest_still_run(monkeypatch):
    def boom(_path):
        raise OSError("disk went away")

    monkeypatch.setattr(shutil, "disk_usage", boom)
    rows = _rows()
    assert rows["disk"]["status"] == "fail"
    assert "disk went away" in rows["disk"]["detail"]
    assert "gemini key" in rows and "feature: dubbing" in rows


def test_missing_ffmpeg_fails_the_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert doctor.main([]) == 1
    rows = _rows()
    assert rows["ffmpeg"]["status"] == "fail" and rows["ffmpeg"]["fix"]


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                    reason="needs ffmpeg and ffprobe on PATH")
def test_missing_optional_keys_do_not_fail_the_exit_code(monkeypatch, capsys):
    for name in ("TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", "UPLOAD_POST_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert doctor.main([]) == 0
    rows = _rows()
    assert rows["twitch keys"]["status"] == "skip"
    assert rows["upload-post key"]["status"] == "skip"


def test_feature_table_follows_the_environment(monkeypatch):
    monkeypatch.setenv("DISABLED_FEATURES", "dubbing")
    rows = _rows()
    assert rows["feature: dubbing"]["status"] == "skip"
    assert rows["feature: dubbing"]["fix"] == "FEATURE_DUBBING=1 turns it on."
    assert rows["feature: hook_overlay"]["status"] == "ok"


def test_cpu_only_machine_has_no_device_warnings(monkeypatch):
    real_which = shutil.which
    monkeypatch.setitem(sys.modules, "torch", None)  # import torch -> ImportError
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "nvidia-smi" else real_which(name))
    monkeypatch.delenv("WHISPER_DEVICE", raising=False)
    rows = _rows()
    assert rows["gpu"]["status"] == "skip"
    assert not [n for n, r in rows.items() if n.startswith("device:") and r["status"] == "warn"]

    monkeypatch.setenv("WHISPER_DEVICE", "cuda")  # asks for a card that is not there
    assert _rows()["device: whisper"]["status"] == "warn"


def test_idle_gpu_flags_the_cpu_stages_with_the_setting_to_change(monkeypatch):
    cuda = types.SimpleNamespace(is_available=lambda: True,
                                 mem_get_info=lambda: (6 * 2**30, 8 * 2**30),
                                 get_device_name=lambda i: "Test GPU")
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=cuda))
    monkeypatch.delenv("WHISPER_DEVICE", raising=False)
    rows = _rows()
    assert rows["gpu"] == {"name": "gpu", "status": "ok", "detail": "Test GPU, 6144 MB free", "fix": ""}
    assert rows["device: whisper"]["status"] == "warn"
    assert "WHISPER_DEVICE=cuda" in rows["device: whisper"]["fix"]
    assert rows["device: encoder"]["status"] == "warn"

    monkeypatch.setenv("WHISPER_DEVICE", "cuda")
    assert _rows()["device: whisper"]["status"] == "ok"
