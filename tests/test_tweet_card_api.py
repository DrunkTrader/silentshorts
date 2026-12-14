import asyncio
import io
import json

import httpx
import pytest

app_module = pytest.importorskip("silentshorts.api.app")
tweet_card_routes = pytest.importorskip("silentshorts.api.routes.tweet_card")
PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from silentshorts.layouts import tweet_card, tweet_card_config as cfg  # noqa: E402


def call(method, path, **kw):
    async def go():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.request(method, path, **kw)
    return asyncio.run(go())


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(app_module, "THUMBNAILS_DIR", str(tmp_path / "thumbs"))
    return tmp_path


def image_bytes(size=(64, 64), fmt="PNG", color=(10, 200, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


def upload(data, name="a.png", ctype="image/png"):
    return call("POST", "/api/tweet-card/avatar", files={"file": (name, data, ctype)})


def test_avatar_upload_stores_a_square_png_and_returns_id_and_url(store):
    r = upload(image_bytes((600, 200)))
    assert r.status_code == 200
    body = r.json()
    assert len(body["id"]) == 32 and body["url"] == f"/thumbnails/tweet_local/{body['id']}.png"
    with Image.open(store / "thumbs" / "tweet_local" / f"{body['id']}.png") as img:
        assert img.format == "PNG" and img.size == (tweet_card.AVATAR_OUT_PX,) * 2


def test_wide_avatar_is_cropped_to_its_centre(store):
    wide = Image.new("RGB", (600, 200), (255, 0, 0))
    for x in range(200, 400):
        for y in range(200):
            wide.putpixel((x, y), (0, 255, 0))
    buf = io.BytesIO()
    wide.save(buf, "PNG")
    avatar_id = upload(buf.getvalue()).json()["id"]
    with Image.open(store / "thumbs" / "tweet_local" / f"{avatar_id}.png") as img:
        assert img.getpixel((5, 200))[:3] == (0, 255, 0) and img.getpixel((394, 200))[:3] == (0, 255, 0)


@pytest.mark.parametrize("fmt,name", [("JPEG", "a.jpg"), ("WEBP", "a.webp")])
def test_jpeg_and_webp_are_accepted(store, fmt, name):
    assert upload(image_bytes(fmt=fmt), name).status_code == 200


def test_the_image_decides_not_the_name(store):
    assert upload(image_bytes(), "photo.txt", "text/plain").status_code == 200
    assert upload(b"definitely not an image", "photo.png").status_code == 415
    assert upload(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "a.svg", "image/svg+xml").status_code == 415
    assert upload(image_bytes(fmt="GIF"), "a.gif", "image/gif").status_code == 415
    assert upload(b"", "empty.png").status_code == 415


def test_oversized_files_and_dimensions_are_refused(store):
    assert upload(b"0" * (5_000_001)).status_code == 413
    assert upload(image_bytes((2049, 8))).status_code == 415
    assert upload(image_bytes((2048, 8))).status_code == 200


def test_old_avatars_are_pruned(store, monkeypatch):
    monkeypatch.setattr(tweet_card_routes, "TWEET_CARD_MAX_AVATARS", 2)
    for _ in range(4):
        assert upload(image_bytes()).status_code == 200
    assert len(list((store / "thumbs" / "tweet_local").glob("*.png"))) == 2


def test_profile_starts_empty_and_round_trips(store):
    first = call("GET", "/api/tweet-card/profile").json()
    assert first["config"] == {} and first["effective"]["footer"]["text"].startswith("Like & Subscribe")
    avatar = upload(image_bytes()).json()["id"]
    put = call("PUT", "/api/tweet-card/profile", json={"profile": {"name": "Me", "avatar": avatar}, "stats": {"likes": "1.2M"}})
    assert put.status_code == 200
    got = call("GET", "/api/tweet-card/profile").json()
    assert got["config"]["profile"]["name"] == "Me" and got["effective"]["stats"]["likes"] == "1.2M"
    assert (store / "uploads" / "tweet_card" / "local" / "tweet_card_profile.json").is_file()
    replaced = call("PUT", "/api/tweet-card/profile", json={"footer": {"enabled": False}}).json()
    assert replaced["config"] == {"footer": {"enabled": False}}


@pytest.mark.parametrize("body,needle", [
    ({"profle": {}}, "profle: unknown key"),
    ({"profile": {"nmae": "x"}}, "profile.nmae: unknown key"),
    ({"colors": {"text": "red"}}, "colors.text"),
    ({"profile": {"avatar": "/etc/passwd"}}, "profile.avatar"),
    ({"profile": {"avatar": "f" * 32}}, "unknown avatar id"),
    ({"headline": {"font": {"font_path": "/etc/passwd"}}}, "font files cannot be set over the API"),
    ({"window": {"y": 5}}, "leaves the card"),
    ([1, 2], "JSON object"),
])
def test_invalid_profiles_are_refused_with_the_reason(store, body, needle):
    r = call("PUT", "/api/tweet-card/profile", json=body)
    assert r.status_code == 400 and needle in r.json()["detail"]
    assert call("GET", "/api/tweet-card/profile").json()["config"] == {}


def test_process_rejects_a_bad_per_job_config_before_doing_any_work(store, monkeypatch):
    async def key(request):
        return "k"

    monkeypatch.setattr(app_module, "resolve_gemini", key)
    r = call("POST", "/api/process", data={"url": "https://example.com/v", "acknowledged": "true",
                                           "layouts": "tweet_card", "tweet_card": '{"profile": {"nmae": 1}}'})
    assert r.status_code == 400 and "profile.nmae: unknown key" in r.json()["detail"]
    r = call("POST", "/api/process", json={"url": "https://example.com/v", "acknowledged": True,
                                           "layouts": ["tweet_card"], "tweet_card": "not json"})
    assert r.status_code == 400


def test_job_env_carries_profile_avatar_dir_and_the_validated_job_config(store):
    env = asyncio.run(app_module._tweet_card_job_env(None, None, {"profile": {"name": "Job"}}))
    assert json.loads(env[cfg.ENV_JOB]) == {"profile": {"name": "Job"}}
    assert env[cfg.ENV_PROFILE_FILE].endswith("tweet_card_profile.json")
    assert env[cfg.ENV_AVATAR_DIR].endswith("tweet_local")
    assert asyncio.run(app_module._tweet_card_job_env(None, None, None))[cfg.ENV_JOB] == ""


def test_saved_profile_reaches_a_job_and_the_job_config_wins(store):
    call("PUT", "/api/tweet-card/profile", json={"profile": {"name": "Saved", "handle": "@saved"}})
    env = asyncio.run(app_module._tweet_card_job_env(None, None, {"profile": {"name": "Job"}}))
    loaded = cfg.load(env)
    assert (loaded.profile.name, loaded.profile.handle) == ("Job", "@saved")


def test_preview_returns_a_png_and_uses_the_saved_profile(store, monkeypatch):
    seen = {}

    def fake(card, out, timeout=0):
        seen["card"] = card
        Image.new("RGB", (1080, 1920), (1, 2, 3)).save(out, "PNG")

    monkeypatch.setattr(tweet_card, "render_preview", fake)
    call("PUT", "/api/tweet-card/profile", json={"profile": {"name": "Saved"}})
    r = call("POST", "/api/tweet-card/preview", json={"footer": {"text": "Hi"}})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(r.content)).size == (1080, 1920)
    assert seen["card"].config.profile.name == "Saved" and seen["card"].config.footer.text == "Hi"
    assert call("POST", "/api/tweet-card/preview", json={"bad": 1}).status_code == 400


@pytest.mark.parametrize("error,needle", [
    (tweet_card.RenderBusy("x"), "already rendering"),
    (tweet_card.RemotionUnavailable("x"), "Remotion and Chrome"),
])
def test_preview_answers_503_when_busy_or_unavailable(store, monkeypatch, error, needle):
    def boom(card, out, timeout=0):
        raise error

    monkeypatch.setattr(tweet_card, "render_preview", boom)
    r = call("POST", "/api/tweet-card/preview", json={})
    assert r.status_code == 503 and needle in r.json()["detail"]


def test_only_one_still_renders_at_a_time(monkeypatch):
    assert tweet_card._still_lock.acquire(blocking=False)
    try:
        with pytest.raises(tweet_card.RenderBusy):
            tweet_card.render_card_png({}, "/dev/null", wait=False)
    finally:
        tweet_card._still_lock.release()


def test_endpoints_keep_the_entitlement_gate_in_cloud_mode(store, monkeypatch):
    from fastapi import HTTPException

    async def deny(request):
        raise HTTPException(status_code=402, detail="needs a plan")

    monkeypatch.setattr(app_module, "require_managed_entitlement", deny)
    for method, path in (("POST", "/api/tweet-card/preview"), ("PUT", "/api/tweet-card/profile"),
                         ("GET", "/api/tweet-card/profile")):
        assert call(method, path, json={}).status_code == 402
    assert upload(image_bytes()).status_code == 402


def test_cloud_callers_need_an_account_and_get_their_own_folders(store, monkeypatch):
    async def entitled(request):
        return None

    owner = {"id": None}

    async def whose(request):
        return owner["id"]

    monkeypatch.setattr(app_module, "BILLING_ENABLED", True)
    monkeypatch.setattr(app_module, "require_managed_entitlement", entitled)
    monkeypatch.setattr(app_module, "_owner_id", whose)
    assert upload(image_bytes()).status_code == 401
    owner["id"] = "user-1"
    body = upload(image_bytes()).json()
    assert body["url"].startswith("/thumbnails/tweet_user-1/")
    assert (store / "thumbs" / "tweet_user-1" / ".owner").read_text() == "user-1"
    call("PUT", "/api/tweet-card/profile", json={"profile": {"name": "One"}})
    owner["id"] = "user-2"
    assert call("GET", "/api/tweet-card/profile").json()["config"] == {}
    bad = call("PUT", "/api/tweet-card/profile", json={"profile": {"avatar": body["id"]}})
    assert bad.status_code == 400


def test_profile_view_carries_the_avatar_url_after_reload(store):
    assert call("GET", "/api/tweet-card/profile").json()["avatar_url"] is None
    up = upload(image_bytes()).json()
    put = call("PUT", "/api/tweet-card/profile", json={"profile": {"avatar": up["id"]}}).json()
    assert put["avatar_url"] == up["url"]
    got = call("GET", "/api/tweet-card/profile").json()
    assert got["avatar_url"] == up["url"] and got["config"]["profile"]["avatar"] == up["id"]
    assert call("GET", up["url"]).status_code in (200, 404)
    call("PUT", "/api/tweet-card/profile", json={"profile": {"name": "No avatar"}})
    assert call("GET", "/api/tweet-card/profile").json()["avatar_url"] is None


def test_every_telegram_editable_field_round_trips_through_the_profile(store):
    body = {"headline": {"highlight": "marker", "highlight_color": "#FF3B30", "font": {"family": "Figtree"}},
            "stats": {"enabled": False, "likes": "1.2M", "font": {"family": "Figtree"}},
            "profile": {"badge_color": "#1DA1F2", "show_menu_dots": False, "show_badge": True,
                        "font": {"family": "Liberation Serif"}},
            "footer": {"font": {"family": "Archivo Black"}}, "date": {"font": {"family": "Figtree"}},
            "captions": {"font": {"family": "Figtree"}}}
    assert call("PUT", "/api/tweet-card/profile", json=body).status_code == 200
    got = call("GET", "/api/tweet-card/profile").json()
    assert got["config"] == body
    assert got["effective"]["headline"]["highlight"] == "marker" and got["effective"]["stats"]["enabled"] is False
    assert got["effective"]["profile"]["show_menu_dots"] is False
