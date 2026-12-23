"""The YouTube cookies added in Settings. All cookies here are made up."""
import asyncio
import json
import os
import stat
import subprocess
import sys

import pytest

from silentshorts.integrations import youtube_cookies as yc

SECRET = "made-up-secret-value"


def row(domain=".youtube.com", name="SID", value=SECRET, expiry="1900000000", path="/"):
    return "\t".join([domain, "TRUE" if domain.startswith(".") else "FALSE", path, "TRUE",
                      expiry, name, value])


def export(*rows):
    return "# Netscape HTTP Cookie File\n" + "".join(r + "\n" for r in rows)


GOOD = export(row(), row(name="PREF", value="hl=en", expiry="0"))


@pytest.fixture(autouse=True)
def state(monkeypatch, tmp_path):
    """An own state folder, no .env value, and the variable restored afterwards."""
    monkeypatch.setenv("GOOGLE_ACCOUNTS_DIR", str(tmp_path / "state" / "google"))
    monkeypatch.setenv("YOUTUBE_COOKIES", "")
    monkeypatch.delenv("YOUTUBE_COOKIES")
    monkeypatch.setattr(yc, "_from_dotenv", yc._UNSET)
    return tmp_path / "state"


def test_clean_reads_what_exporters_write():
    text = "\ufeff" + "\r\n".join([
        "# a comment", "",
        "#HttpOnly_" + row(name="__Secure-3PSID"),
        row(".google.com", "NID", ""),
        row("www.youtube.com", "A", expiry="1900000000.5"),
    ])
    out = yc.clean(text)
    assert out.startswith("# Netscape HTTP Cookie File\n")
    assert "\r" not in out
    assert out.splitlines()[1].startswith("#HttpOnly_.youtube.com\t")
    assert out.splitlines()[2].split("\t")[-2:] == ["NID", ""]
    assert out.splitlines()[3].split("\t")[4] == "1900000000"
    assert yc.clean(out) == out


def test_clean_output_loads_in_yt_dlp(tmp_path):
    cookies = pytest.importorskip("yt_dlp.cookies")
    file = tmp_path / "c.txt"
    file.write_text(yc.clean("#HttpOnly_" + row() + "\n" + row("youtube.com", "B")), encoding="utf-8")
    jar = cookies.YoutubeDLCookieJar(str(file))
    jar.load()
    assert sorted(c.name for c in jar) == ["B", "SID"]


def test_other_sites_are_dropped():
    out = yc.clean(export(row(), row(".bank.example", "session", "other-secret"),
                          row(".notyoutube.com"), row(".youtube.com.evil.example")))
    assert [line.split("\t")[0] for line in out.splitlines()[1:]] == [".youtube.com"]


@pytest.mark.parametrize("text, hint", [
    ("", "Netscape format"),
    (json.dumps([{"name": "SID", "value": SECRET}]), "Netscape format"),
    (f"SID={SECRET}; HSID={SECRET}", "Netscape format"),
    (export(row(".google.com")), "no YouTube cookies"),
    (export(row(".bank.example")), "no YouTube cookies"),
    (export(row(name="PREF")), "Sign in to YouTube first"),
    (export(row(name="PREF"), row(".google.com")), "Sign in to YouTube first"),
    (export(row(), *[row(name=f"n{i}", value="x" * 1000) for i in range(130)]), "too many cookies"),
])
def test_refusals_say_what_to_do_and_quote_nothing(text, hint):
    with pytest.raises(ValueError, match=hint) as refused:
        yc.clean(text)
    assert SECRET not in str(refused.value)


def test_saved_cookies_win_over_dotenv_until_removed(monkeypatch, state):
    monkeypatch.setenv("YOUTUBE_COOKIES", "from-dotenv")
    yc.load()
    assert os.environ["YOUTUBE_COOKIES"] == "from-dotenv"
    yc.save(GOOD)
    assert os.environ["YOUTUBE_COOKIES"] == yc.clean(GOOD)
    assert (state / "youtube_cookies.txt").read_bytes() == yc.clean(GOOD).encode()

    monkeypatch.setattr(yc, "_from_dotenv", yc._UNSET)     # a restart
    monkeypatch.setenv("YOUTUBE_COOKIES", "from-dotenv")
    yc.load()
    yc.load()
    assert os.environ["YOUTUBE_COOKIES"] == yc.clean(GOOD)
    assert yc.status()["source"] == "app"

    yc.forget()
    yc.forget()
    assert os.environ["YOUTUBE_COOKIES"] == "from-dotenv"
    assert not (state / "youtube_cookies.txt").exists()


def test_remove_without_dotenv_leaves_nothing():
    yc.save(GOOD)
    yc.forget()
    assert "YOUTUBE_COOKIES" not in os.environ
    assert yc.status() == {"source": None, "count": 0, "signed_in": False,
                           "expires_at": None, "saved_at": None}


def test_a_broken_saved_file_keeps_the_dotenv_value(monkeypatch, state):
    state.mkdir()
    (state / "youtube_cookies.txt").write_bytes(b"\xff\xfe not cookies")
    monkeypatch.setenv("YOUTUBE_COOKIES", "from-dotenv")
    yc.load()
    assert os.environ["YOUTUBE_COOKIES"] == "from-dotenv"
    assert yc.status()["source"] == "env"


def test_status_reports_the_first_sign_in_to_expire():
    yc.save(export(row(expiry="0"), row(name="LOGIN_INFO", expiry="1800000000"),
                   row(name="__Secure-1PSID", expiry="1900000000"), row(name="PREF", expiry="100")))
    status = yc.status()
    assert (status["count"], status["signed_in"], status["expires_at"]) == (4, True, 1800000000)
    assert status["saved_at"] > 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_file_is_for_its_owner_only(state):
    yc.save(GOOD)
    assert stat.S_IMODE(os.stat(state / "youtube_cookies.txt").st_mode) == 0o600


def test_a_child_load_dotenv_does_not_override(tmp_path):
    pytest.importorskip("dotenv")
    (tmp_path / ".env").write_text("YOUTUBE_COOKIES=from-dotenv\n", encoding="utf-8")
    code = ("import os, sys; from dotenv import load_dotenv; load_dotenv(sys.argv[1]); "
            "print(os.environ['YOUTUBE_COOKIES'])")
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path / ".env")], check=True,
                         capture_output=True, text=True, env={**os.environ, "YOUTUBE_COOKIES": "from-app"})
    assert out.stdout.strip() == "from-app"


# --- the app --------------------------------------------------------------------------

@pytest.fixture
def app_module():
    return pytest.importorskip("silentshorts.api.app")


@pytest.fixture
def web(app_module):
    from starlette.testclient import TestClient
    return TestClient(app_module.app, base_url="http://localhost:8010")


def test_routes_add_show_and_remove_without_answering_a_cookie(web):
    put = web.put("/api/youtube-cookies", json={"text": GOOD})
    got = web.get("/api/youtube-cookies")
    assert put.status_code == got.status_code == 200
    assert got.json() == put.json()
    assert (got.json()["source"], got.json()["count"], got.json()["signed_in"]) == ("app", 2, True)
    removed = web.delete("/api/youtube-cookies")
    assert removed.json()["source"] is None
    for answer in (put, got, removed):
        assert SECRET not in answer.text and "SID" not in answer.text


@pytest.mark.parametrize("body, code", [
    (json.dumps({"text": f"SID={SECRET}"}), 400),
    (json.dumps({"text": [SECRET]}), 400),
    (json.dumps({"txet": SECRET}), 400),
    (json.dumps([SECRET]), 400),
    (SECRET, 400),
    (json.dumps({"text": SECRET * 60_000}), 413),
    (json.dumps({"text": SECRET * 120_000}), 413),
])
def test_refused_bodies_are_never_repeated(web, body, code):
    answer = web.put("/api/youtube-cookies", content=body, headers={"content-type": "application/json"})
    assert answer.status_code == code
    assert SECRET not in answer.text
    assert "YOUTUBE_COOKIES" not in os.environ


def test_another_site_is_refused(web):
    yc.save(GOOD)
    evil = {"origin": "https://evil.example"}
    assert web.get("/api/youtube-cookies", headers=evil).status_code == 403
    assert web.put("/api/youtube-cookies", json={"text": GOOD}, headers=evil).status_code == 403
    assert web.delete("/api/youtube-cookies", headers=evil).status_code == 403
    assert web.get("/api/youtube-cookies", headers={"host": "evil.example"}).status_code == 403
    assert os.environ["YOUTUBE_COOKIES"] == yc.clean(GOOD)


def test_startup_loads_the_saved_file(app_module, monkeypatch):
    class Stop(Exception):
        pass

    def stop():
        raise Stop

    yc.save(GOOD)
    monkeypatch.delenv("YOUTUBE_COOKIES")
    monkeypatch.setattr(app_module, "_recover_jobs_from_disk", stop)

    async def start():
        async with app_module.lifespan(app_module.app):
            pass

    with pytest.raises(Stop):
        asyncio.run(start())
    assert os.environ["YOUTUBE_COOKIES"] == yc.clean(GOOD)


def test_cookies_are_not_written_with_a_job(app_module):
    queued = {**app_module.child_env(), "YOUTUBE_COOKIES": SECRET}     # then replaced
    yc.save(GOOD)
    assert "YOUTUBE_COOKIES" not in app_module._job_options(queued)
    yc.refresh(queued)
    assert queued["YOUTUBE_COOKIES"] == yc.clean(GOOD)
    yc.forget()
    yc.refresh(queued)
    assert "YOUTUBE_COOKIES" not in queued


def test_quality_probe_checks_with_the_current_cookies(monkeypatch, capsys, tmp_path):
    """Not with the copy an earlier download left behind."""
    pytest.importorskip("dotenv")
    import types

    from silentshorts.api import security_utils
    from silentshorts.pipeline import quality_probe

    used = []

    class FakeYDL:
        def __init__(self, opts):
            self.file = opts.get("cookiefile")
            if self.file:
                with open(self.file, encoding="utf-8") as f:
                    used.append((self.file, f.read()))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            return {"formats": [{"height": 1080, "vcodec": "avc1"}], "duration": 600}

    monkeypatch.setattr(security_utils, "assert_public_url", lambda u: u)
    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))
    monkeypatch.setattr(sys, "argv", ["quality_probe", "--url", "https://youtu.be/abc"])
    monkeypatch.setattr(quality_probe, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("COOKIES_FILE", raising=False)
    monkeypatch.setattr(quality_probe, "_cookies_path", lambda: str(tmp_path / "last_download.txt"))
    (tmp_path / "last_download.txt").write_text("old", encoding="utf-8")

    yc.save(GOOD)
    quality_probe.main()
    assert [content for _, content in used] == [yc.clean(GOOD)]
    assert not os.path.exists(used[0][0])

    used.clear()
    yc.forget()
    quality_probe.main()
    assert used == []
