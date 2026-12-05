"""Live mode: the trigger rules on synthetic streams, and the watcher on FakeObs."""
import ast
import logging
import os
import pathlib
import subprocess
import sys
import time
import types

import pytest

from silentshorts.live import watcher
from silentshorts.live.obs_client import FakeObs, Obs
from silentshorts.live.triggers import Triggers
from silentshorts.live.watcher import Watcher, prune_raw, submit_clip

ROOT = pathlib.Path(__file__).resolve().parent.parent
MIC = {"name": "Mic/Aux", "kind": "wasapi_input_capture"}
DESKTOP = {"name": "Desktop Audio", "kind": "wasapi_output_capture"}


def talk(tr, t0, t1, db=-30.0, speaking=True, step=0.1):
    """Mic samples every step from t0 to t1, swinging db +-6 like real speech."""
    out = []
    for i in range(round((t1 - t0) / step)):
        out += tr.mic_level(round(t0 + i * step, 3), db + (i * 7) % 13 - 6, speaking)
    return out


def chat(tr, t0, n, text="hi"):
    """n messages spread over the 10 s bucket starting at t0."""
    out = []
    for k in range(n):
        out += tr.chat_message(t0 + k * 10 / n, text)
    return out


def steady_chat(tr, t0, t1, per_bucket):
    out = []
    for b in range(int(t0 // 10), int(t1 // 10)):
        out += chat(tr, b * 10, per_bucket)
    return out


# --- shout ------------------------------------------------------------------

def test_shout_fires_once_with_the_moment_at_its_start():
    tr = Triggers()
    assert talk(tr, 0, 60) == []
    moments = talk(tr, 60, 63, db=-10)
    assert len(moments) == 1
    m = moments[0]
    assert (m.t, m.before, m.after, m.kinds) == (60.0, 38.0, 14.0, ["shout"])
    entry = tr.log[0]
    assert entry["kind"] == "shout" and entry["outcome"] == "moment"
    assert entry["t"] == pytest.approx(62.0)
    assert entry["numbers"]["baseline"] == pytest.approx(-30, abs=1)


def test_normal_talk_never_fires():
    tr = Triggers()
    assert talk(tr, 0, 600) == []
    assert tr.log == []


def test_explosion_without_voice_does_not_fire():
    tr = Triggers()
    talk(tr, 0, 60)
    assert talk(tr, 60, 70, db=-3, speaking=False) == []
    assert tr.log == []


def test_a_short_shout_does_not_fire():
    tr = Triggers()
    talk(tr, 0, 60)
    assert talk(tr, 60, 61.5, db=-10) + talk(tr, 61.5, 80) == []


def test_a_long_shout_is_one_trigger():
    tr = Triggers()
    talk(tr, 0, 60)
    talk(tr, 60, 70, db=-10)
    assert [e["kind"] for e in tr.log] == ["shout"]


def test_shout_db_cannot_go_under_13():
    tr = Triggers(shout_db=6)
    talk(tr, 0, 60)
    steady = [tr.mic_level(60 + i / 10, -20.0, True) for i in range(50)]
    assert steady == [[]] * 50  # 10 dB over for 5 s: would fire at 6


# --- chat -------------------------------------------------------------------

def test_chat_spike_fires_12_s_before_its_bucket_closes():
    tr = Triggers()
    steady_chat(tr, 0, 400, per_bucket=1)
    assert chat(tr, 400, 20) == []
    moments = tr.mic_level(411, -60, False)  # any later event closes the bucket
    assert [(m.t, m.kinds) for m in moments] == [(398.0, ["chat"])]
    assert tr.log[-1]["numbers"] == {"messages": 20, "median": 1, "hype": 0}


def test_chat_is_ignored_for_the_first_5_minutes():
    tr = Triggers()
    steady_chat(tr, 0, 200, per_bucket=1)
    chat(tr, 200, 20)
    assert tr.mic_level(211, -60, False) == []
    assert tr.log == []


def test_chat_spike_needs_2_5x_the_median():
    tr = Triggers()
    steady_chat(tr, 0, 400, per_bucket=4)
    chat(tr, 400, 9)
    assert tr.mic_level(410, -60, False) == []
    chat(tr, 410, 10)
    assert len(tr.mic_level(421, -60, False)) == 1


def test_hype_words_need_4_and_a_third_of_the_bucket():
    tr = Triggers()
    steady_chat(tr, 0, 400, per_bucket=6)  # a spike would need 15
    hype = ["LOL", "clip it!", "omg", "\U0001F602", "lol"]
    plain = ["lollipop"] + ["nice"] * 8
    for i, text in enumerate(hype[:4] + plain):
        tr.chat_message(400 + i * 0.5, text)
    assert tr.mic_level(411, -60, False) == []  # 4 of 13: under a third
    for i, text in enumerate(hype + plain[:8]):
        tr.chat_message(411 + i * 0.5, text)
    moments = tr.mic_level(421, -60, False)
    assert [m.kinds for m in moments] == [["chat"]]
    assert tr.log[-1]["numbers"]["hype"] == 5


# --- hotkey, merge, cooldown --------------------------------------------------

def test_hotkey_clips_the_last_50_s_now():
    moments = Triggers().hotkey(500)
    assert [(m.t, m.before, m.after) for m in moments] == [(500, 50.0, 0.0)]


def test_triggers_within_40_s_merge_into_one_higher_scored_moment():
    tr = Triggers()
    talk(tr, 0, 60)
    first = talk(tr, 60, 63, db=-10)[0]
    talk(tr, 63, 80)
    assert talk(tr, 80, 83, db=-10) == []
    assert first.score == 2 and first.kinds == ["shout", "shout"]
    talk(tr, 83, 130)
    later = talk(tr, 130, 133, db=-10)
    assert [m.t for m in later] == [130.0]
    assert [e["outcome"] for e in tr.log] == ["moment", "merged", "moment"]


def test_chat_lag_merges_a_chat_spike_into_the_shout_it_follows():
    tr = Triggers(warmup_s=0)
    talk(tr, 0, 60)
    shout = talk(tr, 60, 63, db=-10)[0]
    chat(tr, 60, 20)
    assert talk(tr, 70, 72) == []  # bucket 60-70 closes: moment at 58, merged
    assert shout.kinds == ["shout", "chat"]


def test_cooldown_drops_a_trigger_past_the_merge_window():
    tr = Triggers(merge_s=10, cooldown_s=40)
    talk(tr, 0, 60)
    first = talk(tr, 60, 63, db=-10)[0]
    talk(tr, 63, 85)
    assert talk(tr, 85, 88, db=-10) == []
    talk(tr, 88, 110)
    assert len(talk(tr, 110, 113, db=-10)) == 1
    assert first.score == 1
    assert [e["outcome"] for e in tr.log] == ["moment", "cooldown", "moment"]


def test_a_hotkey_always_makes_its_own_moment():
    tr = Triggers()
    talk(tr, 0, 60)
    talk(tr, 60, 63, db=-10)
    assert len(tr.hotkey(70)) == 1


# --- watcher on FakeObs ---------------------------------------------------------

class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def disk(monkeypatch):
    gb = {"free": 100.0}
    monkeypatch.setattr(watcher, "free_gb", lambda *paths: gb["free"])
    return gb


@pytest.fixture
def rig(tmp_path, disk):
    obs_dir, raw = tmp_path / "obs", tmp_path / "raw"
    obs_dir.mkdir()
    raw.mkdir()
    obs = FakeObs(inputs=[DESKTOP, MIC], replay_dir=str(obs_dir))
    sent, clock = [], Clock()

    def submit(path):
        sent.append(path)
        return 200, {"job_id": "job"}

    w = Watcher(obs, str(obs_dir), str(raw), mic="Mic/Aux", submit=submit,
                clock=clock, sleep=lambda s: None)
    obs.subscribe_volume(w.on_volume)
    return types.SimpleNamespace(w=w, obs=obs, clock=clock, sent=sent, obs_dir=obs_dir, raw=raw)


def meter(rig, name, t0, t1, db):
    for i in range(round((t1 - t0) * 10)):
        rig.clock.t = 1000.0 + t0 + i / 10
        rig.obs.volume(name, db + (i * 7) % 13 - 6)
    rig.w.step()


def test_a_shout_is_saved_after_14_s_copied_and_submitted(rig):
    meter(rig, "Desktop Audio", 0, 60, -5)  # loud game: not the mic
    meter(rig, "Mic/Aux", 0, 60, -30)
    meter(rig, "Mic/Aux", 60, 63, -10)
    assert rig.obs.saves == 0 and len(rig.w.pending) == 1
    rig.clock.t = 1000.0 + 74.0
    rig.w.step()
    assert rig.obs.saves == 1
    assert rig.sent == [str(rig.raw / "Replay 1.mkv")]
    assert (rig.raw / "Replay 1.mkv").read_bytes() == (rig.obs_dir / "Replay 1.mkv").read_bytes()
    assert '"kind": "shout"' in (rig.raw / "triggers.jsonl").read_text()


def test_hotkey_saves_at_once_and_ignores_a_growing_recording(rig):
    rec = rig.obs_dir / "stream.mkv"
    rec.write_bytes(b"x")
    os.utime(rec, (time.time() + 60, time.time() + 60))  # newest file in the folder
    rig.w.on_hotkey()
    rig.w.step()
    assert rig.sent == [str(rig.raw / "Replay 1.mkv")]


def test_a_stopped_replay_buffer_is_restarted_and_the_moment_skipped(rig):
    rig.obs.replay_on = False
    rig.w.on_hotkey()
    rig.w.step()
    assert (rig.obs.restarts, rig.obs.saves, rig.sent) == (1, 0, [])


def test_low_disk_skips_the_save(rig, disk):
    disk["free"] = 1.0
    rig.w.on_hotkey()
    rig.w.step()
    assert (rig.obs.saves, rig.sent) == (0, [])


def test_a_vanished_replay_folder_loses_the_clip_without_raising(rig):
    rig.obs_dir.rmdir()
    rig.w.on_hotkey()
    rig.w.step()
    assert (rig.obs.saves, rig.sent) == (0, [])


def test_a_failed_submit_keeps_the_raw_file(rig):
    def down(path):
        raise ConnectionError("refused")
    rig.w.submit = down
    rig.w.on_hotkey()
    rig.w.step()
    assert (rig.raw / "Replay 1.mkv").exists()


def test_raw_files_age_out_and_the_obs_folder_is_never_touched(rig):
    old = time.time() - 8 * 86400
    for path in (rig.raw / "old.mkv", rig.obs_dir / "old.mkv"):
        path.write_bytes(b"x")
        os.utime(path, (old, old))
    rig.w.on_hotkey()
    rig.w.step()
    assert not (rig.raw / "old.mkv").exists()
    assert (rig.raw / "Replay 1.mkv").exists()
    assert (rig.obs_dir / "old.mkv").exists()


def test_prune_raw_keeps_files_younger_than_the_limit(tmp_path):
    (tmp_path / "new.mkv").write_bytes(b"x")
    assert prune_raw(str(tmp_path), days=7) == []
    assert prune_raw(str(tmp_path), days=7, now=time.time() + 8 * 86400) == ["new.mkv"]


def test_submit_posts_the_file_like_an_upload(tmp_path, monkeypatch):
    import httpx
    clip = tmp_path / "Replay.mkv"
    clip.write_bytes(b"video")
    seen = {}

    def post(url, headers, data, files, timeout):
        name, f = files["file"]
        seen.update(url=url, headers=headers, data=data, name=name, body=f.read())
        return httpx.Response(200, json={"job_id": "abc"})

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.delenv("SILENTSHORTS_API_BASE", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.setenv("SILENTSHORTS_API_KEY", "osk_live_secret")
    assert submit_clip(str(clip)) == (200, {"job_id": "abc"})
    assert seen["url"] == "http://127.0.0.1:8000/api/process"
    assert seen["headers"] == {"X-API-Key": "osk_live_secret"}
    assert seen["data"]["acknowledged"] == "true"
    assert (seen["name"], seen["body"]) == ("Replay.mkv", b"video")


# --- gate, doctor, secrets ----------------------------------------------------------

@pytest.fixture
def live_on(monkeypatch, tmp_path):
    monkeypatch.setenv("FEATURE_LIVE_OBS", "1")
    monkeypatch.setenv("OBS_REPLAY_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)


def test_watcher_refuses_to_start_unless_enabled(monkeypatch):
    for k in ("FEATURE_LIVE_OBS", "ENABLED_FEATURES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(watcher.Obs, "from_env", lambda: pytest.fail("connected to OBS"))
    with pytest.raises(SystemExit, match="Live mode is off"):
        watcher.run()


def test_watcher_refuses_to_start_on_low_disk(live_on, disk, monkeypatch):
    disk["free"] = 4.0
    monkeypatch.setattr(watcher.Obs, "from_env", lambda: pytest.fail("connected to OBS"))
    with pytest.raises(SystemExit, match="only 4.0 GB free"):
        watcher.run()


def test_watcher_refuses_when_obs_has_no_replay_buffer(live_on, disk, monkeypatch):
    monkeypatch.setattr(watcher.Obs, "from_env", lambda: FakeObs(inputs=[MIC], replay_on=None))
    with pytest.raises(SystemExit, match="Settings > Output > Replay Buffer"):
        watcher.run()


def test_doctor_reports_ready_in_plain_words(live_on, disk, capsys):
    assert watcher.doctor(connect=lambda: FakeObs(inputs=[DESKTOP, MIC])) == 0
    out = capsys.readouterr().out
    assert "microphone found: Mic/Aux" in out and "replay buffer is on" in out


def test_doctor_names_what_to_fix(live_on, disk, capsys):
    assert watcher.doctor(connect=lambda: FakeObs(inputs=[DESKTOP], replay_on=False)) == 1
    out = capsys.readouterr().out
    assert "no microphone input found" in out and "replay buffer is off" in out

    assert watcher.doctor(connect=lambda: FakeObs(inputs=[MIC], replay_on=None)) == 1
    assert "replay buffer is not enabled" in capsys.readouterr().out

    def refused():
        raise ConnectionRefusedError("nothing listening")
    assert watcher.doctor(connect=refused) == 1
    assert "cannot reach OBS" in capsys.readouterr().out


def test_secrets_never_reach_output_or_logs(live_on, disk, monkeypatch, capsys, caplog):
    monkeypatch.setenv("OBS_PASSWORD", "obs-hunter2")
    monkeypatch.setenv("SILENTSHORTS_API_KEY", "osk_hunter2")
    fake = types.ModuleType("obsws_python")

    class ReqClient:  # the real one logs its settings, password included, at INFO
        def __init__(self, **kw):
            logging.getLogger("obsws_python.baseclient").info("password='%s'", kw["password"])

        def disconnect(self):
            pass

    fake.ReqClient = ReqClient
    monkeypatch.setitem(sys.modules, "obsws_python", fake)
    caplog.set_level(logging.DEBUG)
    Obs.from_env().close()
    watcher.doctor(connect=lambda: FakeObs(inputs=[MIC]))
    captured = capsys.readouterr()
    for text in (captured.out, captured.err, caplog.text):
        assert "hunter2" not in text


def test_live_imports_no_optional_dependency():
    code = ("import sys, silentshorts.live.watcher, silentshorts.live.__main__; "
            "assert not {'obsws_python', 'httpx'} & set(sys.modules)")
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True)


def test_nothing_else_imports_live_at_module_level():
    for path in (ROOT / "silentshorts").rglob("*.py"):
        if "live" in path.relative_to(ROOT / "silentshorts").parts:
            continue
        top = ast.parse(path.read_text(encoding="utf-8")).body
        nodes = top + [n for s in top if isinstance(s, (ast.If, ast.Try)) for n in ast.walk(s)]
        for node in nodes:
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            else:
                continue
            assert not any(n.split(".")[:2] == ["silentshorts", "live"] for n in names), path
