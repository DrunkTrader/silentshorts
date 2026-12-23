"""Google accounts in the app: sign-in, channels per clip, and the Drive watcher,
against a fake Google that keeps a small Drive in memory."""
import asyncio
import json
import os
import stat
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from silentshorts.integrations import drive_watch
from silentshorts.integrations import google_accounts as ga
from silentshorts.integrations import publish_queue as pq
from silentshorts.integrations import youtube_upload as yt
from test_publish_queue import CLIP, NOW0, Rig, run
from test_telegram_queue import press, say, shown, toast

CID, SECRET = "123-abc.apps.googleusercontent.com", "GOCSPX-secret_value"
F = {"input": "in" * 8, "processing": "pr" * 8, "done": "do" * 8, "failed": "fa" * 8}
JOB = "job-drive"


class Google:
    """accounts.google.com, YouTube and Drive, behind one httpx transport."""

    def __init__(self):
        self.who = {"channel": ("UCone", "First"), "drive": ("acc1", "me@example.com")}
        self.files = {v: {"name": k, "folder": True, "parents": [], "trashed": False} for k, v in F.items()}
        self.uploads, self.refused, self.n, self.fail = [], set(), 0, {}
        self.scope = None

    def add(self, name, parent, size=9):
        self.n += 1
        ident = f"file{self.n:08}"
        self.files[ident] = {"name": name, "folder": False, "parents": [parent], "trashed": False, "body": b"x" * size}
        return ident

    def tree(self, parent):
        return sorted(f["name"] for f in self.files.values() if parent in f["parents"] and not f["trashed"])

    def folder(self, name):
        return next(i for i, f in self.files.items() if f["name"] == name and f["folder"])

    def __call__(self, req):
        url, q = req.url, dict(req.url.params)
        path = url.path
        for part, answer in self.fail.items():
            if part in f"{req.method} {path}":
                return answer
        if url.host == "oauth2.googleapis.com":
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            if form["grant_type"] == "authorization_code":
                kind = "drive" if form["code"].startswith("drive") else "youtube"
                return httpx.Response(200, json={"access_token": f"at-{kind}", "refresh_token": f"rt-{form['code']}",
                                                 "scope": self.scope or ga.SCOPES[kind]})
            if form["refresh_token"] in self.refused:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "at:" + form["refresh_token"]})
        if path == "/youtube/v3/channels":
            ident, title = self.who["channel"]
            return httpx.Response(200, json={"items": [{"id": ident, "snippet": {"title": title}}]})
        if path == "/upload/youtube/v3/videos":
            if req.method == "POST":
                self.uploads.append((req.headers["authorization"], json.loads(req.content)))
                return httpx.Response(200, headers={"location": "https://www.googleapis.com/upload/youtube/v3/videos?s=1"})
            return httpx.Response(200, json={"id": "VID", "status": {"privacyStatus": "private"}})
        if path == "/drive/v3/about":
            ident, mail = self.who["drive"]
            return httpx.Response(200, json={"user": {"permissionId": ident, "emailAddress": mail}})
        if path == "/drive/v3/files" and req.method == "GET":
            parent = q["q"].split("'")[1]
            return httpx.Response(200, json={"files": [
                {"id": i, "name": f["name"]} for i, f in self.files.items()
                if parent in f["parents"] and not f["trashed"] and ("video/" not in q["q"] or not f["folder"])]})
        if path == "/drive/v3/files":
            body = json.loads(req.content)
            ident = self.add(body["name"], (body.get("parents") or ["root"])[0])
            self.files[ident]["folder"] = True
            return httpx.Response(200, json={"id": ident})
        if path == "/upload/drive/v3/files":
            if req.method == "POST":
                body = json.loads(req.content)
                return httpx.Response(200, headers={
                    "location": f"https://www.googleapis.com/upload/drive/v3/files?n={body['name']}&p={body['parents'][0]}"})
            return httpx.Response(200, json={"id": self.add(q["n"], q["p"])})
        f = self.files.get(path.rsplit("/", 1)[-1])
        if f is None:
            return httpx.Response(404, json={"error": {"errors": [{"reason": "notFound"}]}})
        if req.method == "PATCH":
            f["trashed"] = json.loads(req.content).get("trashed", f["trashed"])
            f["parents"] = [p for p in f["parents"] if p not in q.get("removeParents", "").split(",")]
            f["parents"] += [q["addParents"]] if q.get("addParents") else []
            return httpx.Response(200, json={})
        if q.get("alt") == "media":
            return httpx.Response(200, content=f["body"])
        return httpx.Response(200, json={
            "name": f["name"], "parents": f["parents"], "trashed": f["trashed"],
            "mimeType": "application/vnd.google-apps.folder" if f["folder"] else "video/mp4",
            "capabilities": {"canAddChildren": True}})


class GRig(Rig):
    """The bot of the queue tests, with the fake Google and a fake job API."""

    def __init__(self, tmp_path, **kw):
        self.google, self.jobs, self.puts, self.active = Google(), {}, [], []
        self.states = ["completed"]
        super().__init__(tmp_path, **kw)

    def _handle(self, req):
        if req.url.host.endswith("googleapis.com"):
            return self.google(req)
        path = req.url.path
        if path == "/health":
            return httpx.Response(200, json={})
        if path == "/api/jobs/active":
            return httpx.Response(200, json={"jobs": self.active})
        if path == "/api/uploads":
            return httpx.Response(200, json={"upload_id": "up1"})
        if path.startswith("/api/uploads/"):
            self.puts.append(req.read() if not hasattr(req, "_content") else req.content)
            return httpx.Response(200, json={})
        if path == "/api/process":
            self.jobs[f"{JOB}-{len(self.jobs)}"] = json.loads(req.content)
            return httpx.Response(200, json={"job_id": list(self.jobs)[-1]})
        if path.startswith("/api/status/" + JOB):
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            return httpx.Response(200, json={"status": state, "logs": ["it broke"], "result": {"clips": [CLIP, CLIP]}})
        return super()._handle(req)


class AsyncTransport(httpx.MockTransport):
    async def handle_async_request(self, request):
        await request.aread()
        return self.handler(request)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for name in ("PUBLISH_SLOTS", "YOUTUBE_DAILY_CAP", "YOUTUBE_DEFAULT_PRIVACY"):
        monkeypatch.delenv(name, raising=False)
    ga._pending.clear()
    ga._bearers.clear()
    r = GRig(tmp_path, n8n_url="", n8n_secret="")
    r.bot.client_factory = lambda: httpx.AsyncClient(transport=AsyncTransport(r._handle))
    monkeypatch.setattr(yt, "client_factory", lambda: httpx.AsyncClient(transport=AsyncTransport(r.google)))
    yield r
    pq.unregister(r.bot)


def connect(rig, kind="youtube", code="c1", **kw):
    url = ga.begin(kind, "http://localhost:8010" + ga.CALLBACK, **(kw or {"client_id": CID, "client_secret": SECRET}))
    state = parse_qs(urlsplit(url).query)["state"][0]

    async def go():
        async with httpx.AsyncClient(transport=AsyncTransport(rig.google)) as c:
            return await ga.finish(c, state, code)
    return url, run(go())


def two_channels(rig):
    connect(rig, code="one")
    rig.google.who["channel"] = ("UCtwo", "Second")
    connect(rig, code="two")


def drive_on(rig):
    connect(rig, "drive", "drive1")
    ga.set_drive(F, True)


def tick(rig):
    watch = drive_watch.DriveWatch(rig.bot)

    async def nap(_s):
        return None
    watch.sleep = nap
    return run(watch.tick())


# --- sign-in ------------------------------------------------------------------------
def test_connecting_a_channel_saves_an_owner_only_file_and_shows_no_secret(rig):
    url, done = connect(rig)
    q = parse_qs(urlsplit(url).query)
    assert q["redirect_uri"] == ["http://localhost:8010/api/google/callback"] and q["access_type"] == ["offline"]
    assert "code_challenge" in q and SECRET not in url and done["title"] == "First"
    path = ga.channel_token("UCone")
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    shown_to_ui = json.dumps([ga.channels(), ga.saved_clients(), ga.drive()])
    assert "rt-" not in shown_to_ui and SECRET not in shown_to_ui and CID not in shown_to_ui


def test_a_sign_in_works_once_and_expires(rig, monkeypatch):
    state = parse_qs(urlsplit(ga.begin("youtube", "http://localhost/x", CID, SECRET)).query)["state"][0]
    ga._pending[state]["until"] = 0

    async def go(s):
        async with httpx.AsyncClient(transport=AsyncTransport(rig.google)) as c:
            await ga.finish(c, s, "c")
    for s in (state, state, "made-up"):
        with pytest.raises(ga.GoogleError, match="expired"):
            run(go(s))


def test_unticked_access_is_refused(rig):
    rig.google.scope = "https://www.googleapis.com/auth/youtube.upload"
    with pytest.raises(ga.GoogleError, match="tick every box"):
        connect(rig)
    assert ga.channels() == []


@pytest.mark.parametrize("cid, secret", [("", SECRET), ("evil.com", SECRET), (CID, ""), (CID, "a b")])
def test_wrong_ids_are_refused(cid, secret):
    with pytest.raises(ga.GoogleError):
        ga.begin("youtube", "http://localhost/x", cid, secret)


def test_a_second_connection_can_reuse_the_google_app(rig):
    connect(rig)
    ref = ga.saved_clients()[0]["ref"]
    url, _ = connect(rig, "drive", "drive1", reuse=ref)
    assert parse_qs(urlsplit(url).query)["client_id"] == [CID] and len(ga.saved_clients()) == 1


# --- channels -----------------------------------------------------------------------
def add(rig, n=1, **kw):
    return run(pq.enqueue("job-1", {"kind": "telegram", "name": "v"}, [CLIP] * n, **kw))


def upload(rig, i=0):
    rig.routes["GET /api/status/job-1"] = httpx.Response(200, json={"result": {"clips": [CLIP] * 3}})
    rig.routes["GET " + urlsplit(CLIP["video_url"]).path] = httpx.Response(200, content=b"MP4")

    async def go():
        await pq.patch(f"job-1:{i}", {"action": "upload_now"})
        await rig.settle()
    run(go())
    return pq.get_item(f"job-1:{i}")


def test_uploads_go_to_the_channel_of_the_clip(rig):
    two_channels(rig)
    add(rig, 2)
    run(pq.patch("job-1:1", {"channel": "UCtwo"}))
    assert upload(rig, 0)["state"] == "uploaded" and upload(rig, 1)["state"] == "uploaded"
    assert [auth for auth, _ in rig.google.uploads] == ["Bearer at:rt-one", "Bearer at:rt-two"]


def test_changing_the_default_does_not_move_scheduled_clips(rig):
    two_channels(rig)
    add(rig, 2)
    run(pq.patch("job-1:0", {"publish_at": NOW0.replace(hour=20).isoformat()}))
    pq.set_settings({"default_channel": "UCtwo"})
    assert [pq.get_item(f"job-1:{i}")["channel_title"] for i in (0, 1)] == ["First", "Second"]


def test_a_removed_channel_fails_the_clip_and_never_uses_another(rig):
    two_channels(rig)
    add(rig)
    run(pq.patch("job-1:0", {"publish_at": NOW0.replace(hour=20).isoformat()}))
    ga.remove("youtube", "UCone")
    item = upload(rig)
    assert item["state"] == "failed" and "not connected any more" in item["error"] and not rig.google.uploads
    run(pq.patch("job-1:0", {"action": "retry", "channel": "UCtwo"}))
    assert upload(rig)["state"] == "uploaded"


def test_a_lost_channel_sign_in_says_which(rig):
    connect(rig, code="one")
    add(rig)
    rig.google.refused.add("rt-one")
    assert "ended the sign-in of First" in upload(rig)["error"]


def test_channel_from_telegram(rig):
    say(rig, "/channel")
    assert "No YouTube channel" in rig.sent_text()[-1]
    two_channels(rig)
    add(rig)
    say(rig, "/channel")
    assert shown(rig)[1] == ["ch:UCone", "ch:UCtwo"]
    press(rig, "ch:UCtwo")
    assert ga.default_channel() == "UCtwo" and toast(rig) == "Changed."
    press(rig, "qd:job-1:0")
    assert "Channel: Second" in shown(rig)[0]
    press(rig, "qz:job-1:0")
    assert pq.get_item("job-1:0")["channel"] == "UCone"
    assert all(len(b.encode()) <= 64 for b in shown(rig)[1])


def test_an_unknown_channel_is_refused(rig):
    connect(rig)
    add(rig)
    with pytest.raises(pq.BadValue):
        run(pq.patch("job-1:0", {"channel": "UCnope"}))


# --- the Drive watcher ----------------------------------------------------------------
def test_a_drive_video_end_to_end(rig):
    connect(rig)
    drive_on(rig)
    rig.bot.data["queue"]["drive_settings"] = {"lay": "tweet_card"}
    vid = rig.google.add("holiday.mp4", F["input"])
    rig.states = ["queued", "processing", "completed"]
    assert tick(rig)
    assert rig.puts == [b"x" * 9]
    job = rig.jobs[f"{JOB}-0"]
    assert job["layouts"] == "tweet_card" and job["upload_id"] == "up1" and job["acknowledged"] is True
    own = rig.google.folder("holiday")
    assert rig.google.files[own]["parents"] == [F["done"]]
    assert rig.google.tree(own) == ["clip_1.mp4", "clip_2.mp4", "holiday.mp4"]
    items = pq.view()["items"]
    assert [i["state"] for i in items] == ["scheduled"] * 2 and items[0]["source"]["drive_file_id"] == vid
    assert rig.bot.data["queue"].get("drive_run") is None
    said = " ".join(rig.sent_text())
    assert "Making clips from holiday.mp4" in said and own in said
    # published: only then the folder goes to the trash
    tick(rig)
    assert not rig.google.files[own]["trashed"]
    for r in rig.bot.data["clips"].values():
        r["state"] = "uploaded"
    tick(rig)
    assert rig.google.files[own]["trashed"] and not any(rig.google.files[i]["trashed"] for i in F.values())


def test_one_job_at_a_time(rig):
    drive_on(rig)
    rig.google.add("a.mp4", F["input"])
    rig.active = [{"job_id": "x"}]
    tick(rig)
    assert rig.google.tree(F["input"]) == ["a.mp4"] and not rig.jobs


def test_a_video_already_in_the_queue_is_not_made_twice(rig):
    connect(rig)
    drive_on(rig)
    vid = rig.google.add("a.mp4", F["input"])
    tick(rig)
    rig.google.files[vid]["parents"] = [F["input"]]
    tick(rig)
    assert len(rig.jobs) == 1 and rig.google.files[vid]["parents"] == [F["done"]]


@pytest.mark.parametrize("state, why", [("failed", "the job failed. it broke"), ("cancelled", "was cancelled")])
def test_a_failed_video_goes_to_failed_and_says_why(rig, state, why):
    drive_on(rig)
    rig.google.add("a.mp4", F["input"])
    rig.states = [state]
    tick(rig)
    assert rig.google.tree(F["failed"]) == ["a.mp4"] and why in rig.sent_text()[-1]
    assert not rig.bot.data["queue"].get("drive_run")


@pytest.mark.parametrize("run_state, jobs, folders", [
    ({}, 1, 1),                                                       # stopped while downloading
    ({"job_id": f"{JOB}-9"}, 0, 1),                                   # stopped while the job ran
    ({"job_id": f"{JOB}-9", "folder_id": "FOLDER", "copied": [0]}, 0, 1)])   # stopped while saving clips
def test_a_restart_goes_on_from_the_saved_step(rig, run_state, jobs, folders):
    connect(rig)
    drive_on(rig)
    vid = rig.google.add("trip.mp4", F["processing"])
    if "folder_id" in run_state:
        own = rig.google.add("trip", F["done"])
        rig.google.files[own]["folder"] = True
        rig.google.add("clip_1.mp4", own)
        run_state = {**run_state, "folder_id": own}
    rig.bot.data["queue"]["drive_run"] = {"file_id": vid, "name": "trip.mp4", "account": "acc1", "folders": F,
                                          "tries": 1, **run_state}
    tick(rig)
    assert len(rig.jobs) == jobs and rig.google.tree(F["done"]) == ["trip"] * folders
    assert rig.google.tree(rig.google.folder("trip")) == ["clip_1.mp4", "clip_2.mp4", "trip.mp4"]
    assert len(pq.view()["items"]) == 2


def test_a_drive_copy_problem_does_not_lose_the_clips(rig):
    connect(rig)
    drive_on(rig)
    rig.google.add("a.mp4", F["input"])
    rig.google.fail["POST /upload/drive/v3/files"] = httpx.Response(403, json={"error": {"errors": [{"reason": "storageQuotaExceeded"}]}})
    tick(rig)
    assert len(pq.view()["items"]) == 2 and "Only 0 of 2 could be saved" in " ".join(rig.sent_text())


def test_switching_the_account_mid_video_changes_nothing_for_it(rig):
    connect(rig)
    drive_on(rig)
    vid = rig.google.add("a.mp4", F["processing"])
    rig.bot.data["queue"]["drive_run"] = {"file_id": vid, "name": "a.mp4", "account": "acc1", "folders": F,
                                          "tries": 1, "job_id": f"{JOB}-9"}
    rig.google.who["drive"] = ("acc2", "other@example.com")
    connect(rig, "drive", "drive2")
    assert ga.drive()["folders"]["input"] is None and not ga.drive()["enabled"]   # its own folders are asked for
    tick(rig)
    item = pq.view()["items"][0]
    assert item["source"]["drive_account"] == "acc1" and rig.google.tree(F["done"]) == ["a"]
    assert os.path.exists(ga._path("drive", "acc1"))      # kept: its folder still has to be cleaned
    for r in rig.bot.data["clips"].values():
        r["state"] = "uploaded"
    tick(rig)
    assert rig.google.files[rig.google.folder("a")]["trashed"]
    tick(rig)
    assert not os.path.exists(ga._path("drive", "acc1")) and os.path.exists(ga._path("drive", "acc2"))


def test_a_lost_sign_in_is_said_once_and_recovers(rig):
    drive_on(rig)
    rig.google.refused.add("rt-drive1")
    ga._bearers.clear()
    for _ in range(3):
        tick(rig)
    assert len([t for t in rig.sent_text() if "connect it again" in t]) == 1
    assert pq.view()["drive"]["state"] == "error"
    rig.google.refused.clear()
    tick(rig)
    assert pq.view()["drive"]["state"] == "idle"


def test_a_video_deleted_from_drive_does_not_block_the_next(rig):
    connect(rig)
    drive_on(rig)
    rig.bot.data["queue"]["drive_run"] = {"file_id": "gone00000001", "name": "a.mp4", "account": "acc1",
                                          "folders": F, "tries": 0}
    rig.google.add("b.mp4", F["input"])
    tick(rig)
    assert "a.mp4 was dropped" in " ".join(rig.sent_text()) and len(rig.jobs) == 1


def test_a_download_that_keeps_failing_gives_up(rig):
    drive_on(rig)
    rig.google.add("a.mp4", F["input"])
    rig.google.fail["GET /drive/v3/files/file"] = None

    def broken(self, ident):
        async def gen():
            raise ga.GoogleError("Google Drive answered HTTP 500 for the download")
            yield b""
        return gen()
    del rig.google.fail["GET /drive/v3/files/file"]
    original, ga.Drive.download = ga.Drive.download, broken
    try:
        for _ in range(drive_watch.FETCH_TRIES + 1):
            tick(rig)
    finally:
        ga.Drive.download = original
    assert rig.google.tree(F["failed"]) == ["a.mp4"] and "could not be downloaded" in rig.sent_text()[-1]


def test_asking_for_one_drive_video_from_telegram(rig):
    say(rig, "/input")
    assert "not set up" in rig.sent_text()[-1]
    connect(rig)
    drive_on(rig)
    ga.set_drive(enabled=False)
    rig.google.add("old.mp4", F["input"])
    want = rig.google.add("want.mp4", F["input"])
    tick(rig)
    assert not rig.jobs                                  # automatic mode is off
    say(rig, "/input")
    text, buttons = shown(rig)
    assert "2 videos" in text and "Automatic mode is off" in text and f"di:{want}" in buttons
    press(rig, f"di:{want}")
    text, buttons = shown(rig)
    assert text.startswith("New job: want.mp4") and "m:ts" in buttons and not {"m:spl", "m:priv"} & set(buttons)
    press(rig, "s:lay:tweet_card", mid=7)
    press(rig, "go", mid=7)
    assert toast(rig) == "Asked for." and rig.bot.drive_wake.is_set()
    rig.active = [{"job_id": "x"}]
    tick(rig)
    assert not rig.jobs                                  # waits for the job that runs
    rig.active = []
    tick(rig)
    assert [j["layouts"] for j in rig.jobs.values()] == ["tweet_card"]
    assert rig.google.tree(F["input"]) == ["old.mp4"] and not rig.bot.data["queue"]["drive_asked"]


def test_automatic_mode_from_telegram(rig):
    drive_on(rig)
    say(rig, "/input")
    press(rig, "dt:")
    assert ga.drive()["enabled"] is False and "Automatic mode is off" in shown(rig)[0]
    press(rig, "dt:")
    assert ga.drive()["enabled"] is True


def test_an_asked_video_that_left_the_folder_is_said(rig):
    drive_on(rig)
    rig.bot.data["queue"]["drive_asked"] = [{"file_id": "gone00000001", "name": "g.mp4", "options": {}}]
    tick(rig)
    assert "g.mp4 is not in the Google Drive input folder" in rig.sent_text()[-1]
    assert not rig.bot.data["queue"]["drive_asked"]


def test_main_folders_are_never_trashed(rig):
    drive_on(rig)
    run(pq.enqueue("job-1", {"kind": "drive", "name": "x", "drive_folder_id": F["done"], "drive_account": "acc1"}, [CLIP]))
    rig.bot.data["clips"]["job-1:0"]["state"] = "uploaded"
    tick(rig)
    assert not rig.google.files[F["done"]]["trashed"]


# --- the routes -----------------------------------------------------------------------
@pytest.fixture
def web(rig, monkeypatch):
    app_module = pytest.importorskip("silentshorts.api.app")
    from starlette.testclient import TestClient

    from silentshorts.api.routes import google
    monkeypatch.setattr(google, "client_factory", lambda: httpx.AsyncClient(transport=AsyncTransport(rig.google)))
    monkeypatch.setattr(app_module, "start_queue", lambda: None)
    return TestClient(app_module.app, base_url="http://localhost:8010")


def test_the_running_panel_says_where_work_comes_from(web, rig, monkeypatch):
    from silentshorts.api import app as app_module
    job = {"status": "processing", "logs": [], "cmd": ["x", "-i", "up/1_a.mp4"]}
    monkeypatch.setattr(app_module, "jobs", {"j-web": job, "j-chat": job, "j-drive": job})
    monkeypatch.setattr(app_module, "_rerender_locks", {})
    rig.bot.jobs["42"] = ["j-chat"]
    queue = rig.bot.data["queue"]
    queue["drive_run"] = {"file_id": "f1", "name": "v.mp4", "job_id": "j-drive"}
    body = web.get("/api/jobs/active").json()
    assert {j["job_id"]: j["origin"] for j in body["jobs"]} == {
        "j-web": "web", "j-chat": "telegram", "j-drive": "drive"}
    assert body["drive"] is None and body["edits"] == [] and body["now"] > 0   # its job says it all
    app_module.jobs.pop("j-drive")
    assert web.get("/api/jobs/active").json()["drive"]["step"] == "saving"
    del queue["drive_run"]["job_id"]
    assert web.get("/api/jobs/active").json()["drive"] == {"name": "v.mp4", "step": "fetching", "error": None}


def test_waiting_drive_videos_are_listed_apart_from_jobs_and_can_be_dropped(web, rig, monkeypatch):
    from silentshorts.api import app as app_module
    monkeypatch.setattr(app_module, "jobs", {})
    rig.bot.data["queue"]["drive_asked"] = [{"file_id": "f1", "name": "a.mp4", "options": {}},
                                            {"file_id": "f2", "name": "b.mp4", "options": {}}]
    rig.bot.drive_waiting = [{"file_id": "f2", "name": "b.mp4"}, {"file_id": "f3", "name": "c.mp4"}]
    body = web.get("/api/jobs/active").json()
    assert body["jobs"] == []                            # the Drive watcher waits while there are jobs
    assert [(w["name"], w["can_cancel"]) for w in body["waiting"]] == [
        ("a.mp4", True), ("b.mp4", False), ("c.mp4", False)]
    assert web.post("/api/jobs/waiting/f1/cancel").status_code == 200
    assert [a["file_id"] for a in rig.bot.data["queue"]["drive_asked"]] == ["f2"]
    assert web.post("/api/jobs/waiting/f1/cancel").status_code == 404


def test_the_running_panel_works_without_the_bot(web, rig, monkeypatch):
    from silentshorts.api import app as app_module
    monkeypatch.setattr(app_module, "jobs", {"j1": {"status": "processing", "logs": []}})
    monkeypatch.setattr(pq, "_bot", None)
    body = web.get("/api/jobs/active").json()
    assert body["jobs"][0]["origin"] == "web" and body["waiting"] == [] and body["drive"] is None
    assert web.post("/api/jobs/waiting/f1/cancel").status_code == 404


def test_automatic_mode_lists_what_waits_in_the_folder(rig):
    drive_on(rig)
    rig.google.add("a.mp4", F["input"])
    rig.active = [{"job_id": "x"}]
    tick(rig)
    assert [w["name"] for w in rig.bot.drive_waiting] == ["a.mp4"]
    ga.set_drive(enabled=False)
    tick(rig)
    assert rig.bot.drive_waiting == []


def test_a_video_dropped_while_the_watcher_looks_is_not_started(rig):
    drive_on(rig)
    ga.set_drive(enabled=False)
    ident = rig.google.add("a.mp4", F["input"])
    rig.bot.data["queue"]["drive_asked"] = [{"file_id": ident, "name": "a.mp4", "options": {}}]
    real = rig.bot._api

    async def api(c, method, path, **kw):
        if path == "/api/jobs/active":
            assert pq.forget_asked(ident)                # the user cancels it at this moment
        return await real(c, method, path, **kw)
    rig.bot._api = api
    tick(rig)
    assert not rig.jobs and rig.google.tree(F["input"]) == ["a.mp4"]


def test_connecting_over_http(web, rig):
    r = web.post("/api/google/connect", json={"kind": "youtube", "origin": "http://localhost:8010",
                                              "client_id": CID, "client_secret": SECRET})
    state = parse_qs(urlsplit(r.json()["url"]).query)["state"][0]
    page = web.get("/api/google/callback", params={"state": state, "code": "c1"}, follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"] == "/#app?tab=settings"
    again = web.get("/api/google/callback", params={"state": state, "code": "c1"})
    assert again.status_code == 400 and "expired" in again.text
    body = web.get("/api/google").text
    assert "First" in body and SECRET not in body and "rt-" not in body
    assert web.get("/api/google/callback", params={"error": "access_denied"}).status_code == 400


def test_other_sites_cannot_touch_the_accounts(web):
    body = {"kind": "youtube", "origin": "http://localhost:8010", "client_id": CID, "client_secret": SECRET}
    assert web.post("/api/google/connect", json=body, headers={"origin": "https://evil.example"}).status_code == 403
    assert web.get("/api/google", headers={"host": "evil.example:8010"}).status_code == 403   # DNS rebinding
    assert web.post("/api/google/connect", json={**body, "origin": "http://192.168.1.5:8010"}).status_code == 400


def test_drive_folders_over_http(web, rig):
    connect(rig, "drive", "drive1")
    links = {k: f"https://drive.google.com/drive/folders/{v}?usp=drive_link" for k, v in F.items()}
    assert web.put("/api/google/drive", json={"enabled": True}).status_code == 400
    bad = web.put("/api/google/drive", json={"folders": {**links, "done": "https://drive.google.com/drive/folders/nothere0000"}})
    assert bad.status_code == 400 and "Done folder" in bad.json()["detail"]
    ok = web.put("/api/google/drive", json={"folders": links, "enabled": True}).json()["drive"]
    assert ok["folders"] == F and ok["enabled"] is True
    same = web.put("/api/google/drive", json={"folders": {**links, "done": links["input"]}})
    assert same.status_code == 400 and "different" in same.json()["detail"]
    made = web.post("/api/google/drive/folders").json()["drive"]["folders"]
    assert len(set(made.values())) == 4 and made["input"] != F["input"]


def test_removing_a_channel_over_http(web, rig):
    connect(rig)
    assert web.delete("/api/google/youtube/UCone").json()["channels"] == []
    assert web.delete("/api/google/youtube/..%2Fx").status_code in (400, 404, 405)
    assert asyncio.iscoroutinefunction(ga.finish)
