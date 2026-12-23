"""Keys sent with a request reach the job's environment and nothing else, and
the pipeline process never sees the server's own credentials."""
import asyncio
import io

import httpx
import pytest

app_module = pytest.importorskip("silentshorts.api.app")
KEYS = {"X-Gemini-Key": "user-gemini-key-0123456789abcdef",
        "X-Twitch-Client-Id": "usertwitchclientid0123456789ab",
        "X-Twitch-Client-Secret": "usertwitchclientsecret01234567"}


@pytest.fixture()
def out(tmp_path, monkeypatch):
    for name, attr in (("output", "OUTPUT_DIR"), ("uploads", "UPLOAD_DIR")):
        (tmp_path / name).mkdir()
        monkeypatch.setattr(app_module, attr, str(tmp_path / name))
    monkeypatch.setattr(app_module, "jobs", {})
    monkeypatch.setattr(app_module, "job_queue", asyncio.Queue())
    for name in ("TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)

    async def no_gate(url, force_low):
        return None

    async def allow(url):
        return None
    monkeypatch.setattr(app_module, "_quality_gate", no_gate)
    monkeypatch.setattr(app_module, "_validate_source_url", allow)
    return tmp_path


def _call(method, path, **kw):
    async def go():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.request(method, path, **kw)
    return asyncio.run(go())


def _submit(headers):
    r = _call("POST", "/api/process", headers=headers,
              json={"url": "https://www.youtube.com/watch?v=ok", "acknowledged": True})
    assert r.status_code == 200, r.text
    return r


def test_request_keys_reach_only_the_job_env(out, capsys):
    resp = _submit(KEYS)
    job_id = resp.json()["job_id"]
    job = app_module.jobs[job_id]
    assert job["env"]["GEMINI_API_KEY"] == KEYS["X-Gemini-Key"]
    assert job["env"]["TWITCH_CLIENT_SECRET"] == KEYS["X-Twitch-Client-Secret"]
    # The child prints every key it holds (say, an SDK error echoing its request).
    leak = "\n".join(f"error calling provider with {v}" for v in KEYS.values()) + "\n"
    app_module.enqueue_output(io.BytesIO(leak.encode()), job_id)
    assert any("***" in line for line in job["logs"])
    files = "".join(p.read_text(errors="replace") for p in out.rglob("*") if p.is_file())
    places = {"argv": " ".join(job["cmd"]), "log": "\n".join(job["logs"]), "files": files,
              "response": resp.text, "status": _call("GET", f"/api/status/{job_id}").text,
              "server output": "".join(capsys.readouterr())}
    for where, text in places.items():
        for key in KEYS.values():
            assert key not in text, where


def test_malformed_twitch_secret_is_ignored(out):
    env = app_module.jobs[_submit({**KEYS, "X-Twitch-Client-Secret": "x"}).json()["job_id"]]["env"]
    assert "TWITCH_CLIENT_ID" not in env and "TWITCH_CLIENT_SECRET" not in env


def test_server_credentials_are_not_passed_to_the_pipeline():
    base = {name: "secret" for name in app_module.CHILD_ENV_DENYLIST}
    assert app_module.child_env({**base, "GEMINI_API_KEY": "k", "YOUTUBE_COOKIES": "c", "PATH": "p"}) == {
        "GEMINI_API_KEY": "k", "YOUTUBE_COOKIES": "c", "PATH": "p"}
