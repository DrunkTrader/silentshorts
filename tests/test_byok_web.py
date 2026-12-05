"""Per-request user keys (``byok_web`` in Cloud, always on self-host).

- Cloud with ``byok_web`` on: an entitled user's own X-Gemini-Key replaces the
  managed key; a user who is not entitled still gets 402, header or not.
- Cloud with it off: a request with key headers builds the same job as one
  without them.
- X-Twitch-Client-Id / X-Twitch-Client-Secret reach the job child through its
  env only.
- No user key is ever written under the job's directories, printed, logged,
  echoed by an endpoint or put in a webhook payload; a resumed job runs on the
  managed key.
"""
import asyncio
import io
import os
from types import SimpleNamespace

import httpx
import pytest

from silentshorts import cloud
from silentshorts.cloud import config

app_module = pytest.importorskip("silentshorts.api.app")

KEYS = {
    "X-Gemini-Key": "AIzaUserOwnGeminiKey-0123456789abcdef",
    "X-Twitch-Client-Id": "usertwitchclientid0123456789ab",
    "X-Twitch-Client-Secret": "usertwitchclientsecret01234567",
    "X-ElevenLabs-Key": "user-elevenlabs-key-0123456789",
    "X-Fal-Key": "user-fal-key-0123456789abcdefgh",
    "X-Upload-Post-Key": "user-upload-post-key-012345678",
}
URL_JOB = {"url": "https://www.youtube.com/watch?v=ok", "acknowledged": True}


def _call(method, path, **kw):
    async def _do():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await getattr(c, method)(path, **kw)
    return asyncio.run(_do())


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    out_root, up_root = tmp_path / "output", tmp_path / "uploads"
    out_root.mkdir()
    up_root.mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(out_root))
    monkeypatch.setattr(app_module, "UPLOAD_DIR", str(up_root))
    monkeypatch.setattr(app_module, "jobs", {})
    monkeypatch.setattr(app_module, "job_queue", asyncio.PriorityQueue())
    for name in ("TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", "FEATURE_BYOK_WEB",
                 "ENABLED_FEATURES", "DISABLED_FEATURES"):
        monkeypatch.delenv(name, raising=False)
    return SimpleNamespace(out=out_root, up=up_root)


async def _no_gate(url, force_low):
    return None


async def _allow(url):
    return None


@pytest.fixture()
def cloud_user(dirs, monkeypatch):
    """Cloud mode, one signed-in entitled free-plan user. Metering is faked to
    return an owner, a reservation and the free plan, so the .owner file, the
    manifest and the watermark paths all run."""
    user = SimpleNamespace(id="u1", plan="free", email=None, entitled=True,
                           upload_post_profile=None)

    async def _user(request):
        return user

    async def _reserve(request, url, input_path, job_id, max_minutes=None, **_kw):
        return user.id, 1, "r1", user.plan, None

    monkeypatch.setattr(app_module, "BILLING_ENABLED", True)
    monkeypatch.setattr(app_module, "cloud", cloud)
    monkeypatch.setattr(app_module, "_cloud_config", config)
    monkeypatch.setattr(app_module, "managed_keys", SimpleNamespace(
        has_active_entitlement=lambda u: u is not None and u.entitled,
        gemini_key=lambda: "managed-gemini", upload_post_key=lambda: "managed-up"))
    monkeypatch.setattr(app_module, "_user_from_request", _user)
    monkeypatch.setattr(app_module, "reserve_process_minutes", _reserve)
    monkeypatch.setattr(app_module, "_quality_gate", _no_gate)
    monkeypatch.setattr(app_module, "_validate_source_url", _allow)
    return user


def _files_text(*roots):
    out = []
    for root in roots:
        for base, _, names in os.walk(root):
            for name in names:
                with open(os.path.join(base, name), "rb") as f:
                    out.append(f.read().decode("utf-8", errors="replace"))
    return "\n".join(out)


def _assert_no_key(text, where):
    for header, value in KEYS.items():
        assert value not in text, f"{header} value leaked into {where}"


def test_user_keys_reach_only_the_job_env(cloud_user, monkeypatch, capsys):
    monkeypatch.setenv("FEATURE_BYOK_WEB", "1")
    resp = _call("post", "/api/process", headers=KEYS, json=URL_JOB)
    assert resp.status_code == 200, resp.text
    job_id = resp.json()["job_id"]
    job = app_module.jobs[job_id]

    env = job["env"]
    assert env["GEMINI_API_KEY"] == KEYS["X-Gemini-Key"]
    assert env["TWITCH_CLIENT_ID"] == KEYS["X-Twitch-Client-Id"]
    assert env["TWITCH_CLIENT_SECRET"] == KEYS["X-Twitch-Client-Secret"]
    assert env["WATERMARK"] == "1"  # free plan: the mark is untouched by BYOK
    _assert_no_key(" ".join(job["cmd"]), "argv")

    job_dir = dirs_out = app_module.OUTPUT_DIR
    assert os.path.exists(os.path.join(job_dir, job_id, ".owner"))
    assert os.path.exists(os.path.join(job_dir, job_id, ".resume.json"))

    # The child prints every key it holds (say, an SDK error echoing its
    # request). The ElevenLabs/fal/Upload-Post headers never enter the job.
    held = (env["GEMINI_API_KEY"], env["TWITCH_CLIENT_ID"], env["TWITCH_CLIENT_SECRET"])
    leak = "\n".join(f"error calling provider with {v}" for v in held) + "\n"
    app_module.enqueue_output(io.BytesIO(leak.encode()), job_id)
    assert any("***" in line for line in job["logs"])
    _assert_no_key("\n".join(job["logs"]), "job log")

    status = _call("get", f"/api/status/{job_id}")
    assert status.status_code == 200
    cfg = _call("get", "/api/config")
    assert cfg.json()["byokWeb"] is True

    sent = {}

    async def _deliver(url, body, secret):
        sent["body"] = body.decode()

    async def _notify():
        job.update(status="failed", webhook_url="https://hooks.example.com/x")
        await app_module._notify_job_webhook(job_id)
        await asyncio.sleep(0)

    monkeypatch.setattr(app_module, "_deliver_webhook", _deliver)
    asyncio.run(_notify())
    assert "***" in sent["body"]

    for text, where in ((_files_text(dirs_out, app_module.UPLOAD_DIR), "files"),
                        (resp.text, "submit response"), (status.text, "status"),
                        (cfg.text, "config"), (sent["body"], "webhook"),
                        ("".join(capsys.readouterr()), "server output")):
        _assert_no_key(text, where)


def test_a_resumed_byok_job_runs_on_the_managed_key(cloud_user, monkeypatch):
    monkeypatch.setenv("FEATURE_BYOK_WEB", "1")
    resp = _call("post", "/api/process", headers=KEYS, json=URL_JOB)
    job_id = resp.json()["job_id"]
    app_module.jobs.clear()  # the server restarted mid-job

    app_module._resume_interrupted_jobs()
    env = app_module.jobs[job_id]["env"]
    assert env["GEMINI_API_KEY"] == "managed-gemini"
    _assert_no_key(" ".join(f"{k}={v}" for k, v in env.items()), "resumed env")


def test_a_key_does_not_buy_access_without_a_plan(cloud_user, monkeypatch):
    monkeypatch.setenv("FEATURE_BYOK_WEB", "1")
    cloud_user.entitled = False
    resp = _call("post", "/api/process", headers=KEYS, json=URL_JOB)
    assert resp.status_code == 402
    assert app_module.jobs == {}
    _assert_no_key(resp.text, "402 response")


def test_flag_off_cloud_ignores_every_key_header(cloud_user):
    with_keys = _call("post", "/api/process", headers=KEYS, json=URL_JOB).json()["job_id"]
    without = _call("post", "/api/process", json=URL_JOB).json()["job_id"]
    a, b = app_module.jobs[with_keys], app_module.jobs[without]
    assert a["env"] == b["env"]
    assert a["env"]["GEMINI_API_KEY"] == "managed-gemini"
    assert a["user_secrets"] == ()
    assert _call("get", "/api/config").json()["byokWeb"] is False


def test_flag_on_without_a_key_keeps_the_managed_key(cloud_user, monkeypatch):
    monkeypatch.setenv("FEATURE_BYOK_WEB", "1")
    job_id = _call("post", "/api/process", headers={"X-Gemini-Key": "short"},
                   json=URL_JOB).json()["job_id"]
    assert app_module.jobs[job_id]["env"]["GEMINI_API_KEY"] == "managed-gemini"


def test_self_host_takes_twitch_headers_when_both_are_well_formed(dirs, monkeypatch):
    monkeypatch.setattr(app_module, "_quality_gate", _no_gate)
    monkeypatch.setattr(app_module, "_validate_source_url", _allow)
    headers = {"X-Gemini-Key": "k", "X-Twitch-Client-Id": KEYS["X-Twitch-Client-Id"],
               "X-Twitch-Client-Secret": KEYS["X-Twitch-Client-Secret"]}
    env = app_module.jobs[_call("post", "/api/process", headers=headers,
                                json=URL_JOB).json()["job_id"]]["env"]
    assert env["GEMINI_API_KEY"] == "k"
    assert env["TWITCH_CLIENT_SECRET"] == KEYS["X-Twitch-Client-Secret"]

    headers["X-Twitch-Client-Secret"] = "x"  # too short to be a credential
    env = app_module.jobs[_call("post", "/api/process", headers=headers,
                                json=URL_JOB).json()["job_id"]]["env"]
    assert "TWITCH_CLIENT_ID" not in env and "TWITCH_CLIENT_SECRET" not in env
