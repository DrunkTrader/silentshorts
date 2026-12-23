"""The shipped n8n workflows: importable shape, no secrets, and in step with the API."""
import json
import re
from pathlib import Path

import pytest

FOLDER = Path(__file__).parent.parent / "integrations" / "n8n"
FLOWS = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in FOLDER.glob("*.json")}


def nodes(flow):
    return {n["name"]: n for n in FLOWS[flow]["nodes"]}


@pytest.mark.parametrize("name", ["drive-to-clips", "youtube-upload", "drive-cleanup"])
def test_every_connection_and_reference_names_a_real_node(name):
    flow, known = FLOWS[name], nodes(name)
    assert len(known) == len(flow["nodes"])   # names are unique
    targets = [t["node"] for out in flow["connections"].values() for branch in out["main"] for t in branch]
    referenced = re.findall(r"\$\('([^']+)'\)", json.dumps(flow))
    assert set(flow["connections"]) | set(targets) | set(referenced) <= set(known)


@pytest.mark.parametrize("name", ["drive-to-clips", "youtube-upload", "drive-cleanup"])
def test_shipped_inactive_and_without_credentials(name):
    assert FLOWS[name]["active"] is False
    assert not [n["name"] for n in FLOWS[name]["nodes"] if "credentials" in n]


def test_the_drive_flow_asks_for_a_schedule_and_only_calls_known_endpoints():
    known = nodes("drive-to-clips")
    assert "auto_schedule: true" in known["Queue and schedule clips"]["parameters"]["jsonBody"]
    urls = {n["parameters"]["url"].split("}}", 1)[1].split("/{{")[0]
            for n in known.values() if ".api_base }}" in str(n["parameters"].get("url"))}
    assert urls == {"/api/publish-queue", "/api/uploads", "/api/process", "/api/status", "/api/jobs",
                    "/api/jobs/active", "/api/publish-queue/enqueue", "/api/publish-queue/drive-status",
                    "{{ $json.video_url }}"}


def test_a_failed_drive_copy_still_queues_the_clips():
    out = FLOWS["drive-to-clips"]["connections"]
    to = lambda name, branch: [t["node"] for t in out[name]["main"][branch]]
    assert to("Create clip folder", 1) == to("Read clips", 1) == ["Queue and schedule clips"]
    known = nodes("drive-to-clips")
    assert known["Queue and schedule clips"]["executeOnce"] is True   # one call, not one per clip
    for name in ("Download clip", "Save clip to Drive", "Tell Telegram: started", "Report idle"):
        assert known[name]["onError"] == "continueRegularOutput"


def test_the_clean_up_only_ever_trashes_what_the_queue_lists():
    known = nodes("drive-cleanup")
    trash = known["Move folder to trash"]["parameters"]
    assert trash["method"] == "PATCH" and json.loads(trash["jsonBody"]) == {"trashed": True}
    assert "$json.folder_id" in trash["url"] and "DELETE" not in json.dumps(FLOWS["drive-cleanup"])


def test_the_upload_webhook_checks_a_header_and_answers_itself():
    hook = nodes("youtube-upload")["Clip arrives"]["parameters"]
    assert hook["authentication"] == "headerAuth" and hook["responseMode"] == "responseNode"
    assert hook["path"] == "silentshorts-youtube" and hook["httpMethod"] == "POST"


def test_nodes_with_an_error_output_are_read_by_output_number():
    """``first()`` answers from the output that leads to the reading node, which for
    these can be the empty error one."""
    flow = FLOWS["drive-to-clips"]
    for name in ("Queue and schedule clips", "Move to done"):
        text = json.dumps(nodes("drive-to-clips")[name], ensure_ascii=False)
        assert "$(\u0027Create clip folder\u0027).first(0)?.json?.id" in text
        assert "$(\u0027Create clip folder\u0027).first()" not in text
    assert flow["connections"]["Create clip folder"]["main"][1]
