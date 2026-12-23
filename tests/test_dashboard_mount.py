"""The API serves the built dashboard at /, without hiding its own routes."""
import pytest

app_module = pytest.importorskip("silentshorts.api.app")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def _app(dist):
    app = FastAPI()

    @app.get("/api/config")
    def config():
        return {"ok": True}
    app_module.mount_dashboard(app, str(dist))
    return TestClient(app)


def test_serves_the_build_next_to_the_api(tmp_path):
    (tmp_path / "index.html").write_text("<title>SilentShorts</title>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("1")
    c = _app(tmp_path)
    page = c.get("/")
    assert page.status_code == 200 and "SilentShorts" in page.text
    # A cached page would keep asking for the assets of an older build.
    assert page.headers["cache-control"] == "no-cache"
    assert c.get("/assets/app.js").text == "1"
    assert c.get("/api/config").json() == {"ok": True}
    assert c.get("/missing").status_code == 404


def test_without_a_build_the_api_runs_alone(tmp_path):
    c = _app(tmp_path / "none")
    assert c.get("/").status_code == 404
    assert c.get("/api/config").status_code == 200
