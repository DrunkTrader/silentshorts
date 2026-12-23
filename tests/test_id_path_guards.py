"""Client-supplied ids that become directory names.

Thumbnail session ids, SaaSShorts retry ids and thumbnail URLs are joined onto
OUTPUT_DIR. A "../<other>" value must never plant ownership of, attach, or
later delete another tenant's folder, and a job whose in-memory record is gone
must still be checked against its on-disk owner.
"""
import asyncio
import os
import uuid

import httpx
import pytest

app_module = pytest.importorskip("silentshorts.api.app")

OWNER = "11111111-1111-4111-8111-111111111111"
ATTACKER = "22222222-2222-4222-8222-222222222222"


class _User:
    def __init__(self, uid):
        self.id = uid
        self.plan = "pro"


def _call(method, path, **kwargs):
    async def _do():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await getattr(client, method)(path, **kwargs)
    return asyncio.run(_do())


def _auth(uid):
    return {"Authorization": f"Bearer {uid}"}


@pytest.fixture()
def cloud(tmp_path, monkeypatch):
    out = tmp_path / "output"
    (out / "thumbnails").mkdir(parents=True)
    (tmp_path / "uploads").mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(out))
    monkeypatch.setattr(app_module, "THUMBNAILS_DIR", str(out / "thumbnails"))
    monkeypatch.setattr(app_module, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(app_module, "jobs", {})

    async def fake_gemini(request):
        return "test-key"
    monkeypatch.setattr(app_module, "resolve_gemini", fake_gemini)

    return out


def _victim_job(out):
    job_id = str(uuid.uuid4())
    job_dir = out / job_id
    job_dir.mkdir()
    (job_dir / ".owner").write_text(OWNER)
    return job_id, job_dir


class TestOwnerMarker:
    pass


class TestSaasRetry:
    pass
