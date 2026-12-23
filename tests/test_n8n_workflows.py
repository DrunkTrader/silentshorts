"""The shipped n8n workflows: importable shape, no secrets, and in step with the API."""
import json
import re
from pathlib import Path

import pytest

FOLDER = Path(__file__).parent.parent / "integrations" / "n8n"
FLOWS = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in FOLDER.glob("*.json")}


def nodes(flow):
    return {n["name"]: n for n in FLOWS[flow]["nodes"]}


@pytest.mark.parametrize("name", ["drive-to-clips", "youtube-upload"])
def test_every_connection_and_reference_names_a_real_node(name):
    flow, known = FLOWS[name], nodes(name)
    assert len(known) == len(flow["nodes"])   # names are unique
    targets = [t["node"] for out in flow["connections"].values() for branch in out["main"] for t in branch]
    referenced = re.findall(r"\$\('([^']+)'\)", json.dumps(flow))
    assert set(flow["connections"]) | set(targets) | set(referenced) <= set(known)


@pytest.mark.parametrize("name", ["drive-to-clips", "youtube-upload"])
def test_shipped_inactive_and_without_credentials(name):
    assert FLOWS[name]["active"] is False
    assert not [n["name"] for n in FLOWS[name]["nodes"] if "credentials" in n]


def test_the_drive_flow_asks_for_a_schedule_and_only_calls_known_endpoints():
    known = nodes("drive-to-clips")
    assert "auto_schedule: true" in known["Queue and schedule clips"]["parameters"]["jsonBody"]
    urls = {n["parameters"]["url"].split("}}", 1)[1].split("/{{")[0]
            for n in known.values() if ".api_base }}" in str(n["parameters"].get("url"))}
    assert urls == {"/api/publish-queue", "/api/uploads", "/api/process", "/api/status", "/api/jobs",
                    "/api/jobs/active", "/api/publish-queue/enqueue"}


def test_the_upload_webhook_checks_a_header_and_answers_itself():
    hook = nodes("youtube-upload")["Clip arrives"]["parameters"]
    assert hook["authentication"] == "headerAuth" and hook["responseMode"] == "responseNode"
    assert hook["path"] == "silentshorts-youtube" and hook["httpMethod"] == "POST"
