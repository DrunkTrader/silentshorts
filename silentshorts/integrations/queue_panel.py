"""Text and ordering for the Telegram queue panel. Pure functions over the
facade's item dicts (publish_queue.Item.json); the bot supplies the clock zone
and the buttons."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable

from silentshorts.integrations import publish_queue as pq

PAGE = 5
INTERVALS = (6, 12, 24)
TITLE_SHOWN = 40
ORDER = {"pending": 0, "scheduled": 1, "failed": 2, "uploading": 3, "uploaded": 4, "skipped": 5}
ICON = {"pending": "⏳", "scheduled": "🗓", "failed": "⚠️", "uploading": "⏫",
        "uploaded": "✅", "skipped": "⏭"}
DEFAULT_NOTE = "Applies to videos still in the queue that follow the default."


def ordered(items) -> list:
    """Waiting, scheduled and failed clips first (scheduled by time), the rest after."""
    return sorted(items, key=lambda i: (ORDER.get(i["state"], 9),
                                        i["publish_at"] or "" if i["state"] == "scheduled" else ""))


def can(item: dict, action: str) -> bool:
    return item["state"] in pq.TRANSITIONS[action][0]


def next_privacy(current: str) -> str:
    cycle = pq.PRIVACIES
    return cycle[(cycle.index(current) + 1) % len(cycle)] if current in cycle else cycle[0]


def visibility(item: dict) -> str:
    return item["effective_privacy"] + ("" if item["privacy"] else " (default)")


def forced_note(item: dict) -> str:
    if not item["forced_private"]:
        return ""
    return f"kept private by YouTube (asked {item['requested_privacy'] or 'public'})"


def status(item: dict, local: Callable[[str], str]) -> str:
    state = item["state"]
    if state == "scheduled" and item["publish_at"]:
        out = f"{local(item['publish_at'])} · {visibility(item)}"
    elif state in ("pending", "uploading"):
        out = f"{'waiting' if state == 'pending' else 'uploading'} · {visibility(item)}"
    elif state == "failed":
        out = f"failed: {(item['error'] or 'unknown error')[:60]}"
    elif state == "uploaded":
        out = "on YouTube"
    else:
        out = state
    note = forced_note(item)
    return f"{out} · {note}" if note else out


def item_line(n: int, item: dict, local: Callable[[str], str]) -> str:
    return f"{n}. {ICON.get(item['state'], '')} {item['title'][:TITLE_SHOWN]} - {status(item, local)}"


def pages(count: int) -> int:
    return max(1, -(-count // PAGE))


def page_of(items: list, page: int) -> tuple:
    """(page number clamped into range, that page's slice of ``items``)."""
    page = min(max(page, 0), pages(len(items)) - 1)
    return page, items[page * PAGE:(page + 1) * PAGE]


def header(items: list, settings: dict) -> str:
    count = lambda state: sum(1 for i in items if i["state"] == state)
    return (f"Publish queue: {count('pending')} waiting, {count('scheduled')} scheduled, "
            f"{count('failed')} failed.\n"
            f"Default visibility: {settings['default_privacy']}. "
            f"Uploads today: {settings['uploads_today']}/{settings['daily_cap']}.")


def list_text(items: list, settings: dict, page: int, local) -> str:
    if not items:
        return "The publish queue is empty."
    page, chunk = page_of(items, page)
    lines = [item_line(page * PAGE + k + 1, i, local) for k, i in enumerate(chunk)]
    foot = f"\nPage {page + 1} of {pages(len(items))}." if pages(len(items)) > 1 else ""
    return header(items, settings) + "\n\n" + "\n".join(lines) + foot


def detail_text(item: dict, local) -> str:
    out = [f"{ICON.get(item['state'], '')} {item['title']}", f"State: {item['state']}"]
    if item["publish_at"] and item["state"] == "scheduled":
        out.append(f"Upload at: {local(item['publish_at'])}")
    owned = "set for this video" if item["privacy"] else "follows the default"
    out.append(f"Visibility: {item['effective_privacy']} ({owned})")
    if item["channel_title"]:
        out.append(f"Channel: {item['channel_title']}")
    if item["source"]["name"]:
        out.append(f"From: {item['source']['kind']} {item['source']['name']}")
    if item["state"] == "failed":
        out.append(f"Error: {item['error'] or 'unknown error'}")
    if item["state"] == "uploaded" and item["youtube_url"]:
        out.append(f"On YouTube: {item['youtube_url']}")
    if forced_note(item):
        out.append(f"Note: {forced_note(item)}")
    return "\n".join(out)


def slots(start: datetime, hours: int, count: int) -> list:
    """The upload times for ``count`` waiting clips: ``start`` then every ``hours`` hours."""
    return [start + timedelta(hours=hours * n) for n in range(count)]
