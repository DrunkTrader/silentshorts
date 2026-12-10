"""The dashboard's allowed actions per state are the facade's transition table."""
import os
import re

from silentshorts.integrations import publish_queue as pq

LIB = os.path.join(os.path.dirname(__file__), "..", "dashboard", "src", "lib", "publishQueue.js")


def dashboard_allowed() -> dict:
    with open(LIB, encoding="utf-8") as f:
        body = re.search(r"const ALLOWED = \{(.*?)\};", f.read(), re.S).group(1)
    return {state: re.findall(r"'([a-z_]+)'", actions)
            for state, actions in re.findall(r"(\w+):\s*\[(.*?)\]", body)}


def test_allowed_actions_per_state_equal_the_transition_table():
    want = {state: {a for a in pq.ACTIONS if state in pq.TRANSITIONS[a][0]} for state in pq.STATES}
    got = dashboard_allowed()
    assert set(got) == set(pq.STATES)
    assert {state: set(actions) for state, actions in got.items()} == want
    assert all(len(actions) == len(set(actions)) for actions in got.values())


def test_the_dashboard_offers_exactly_the_facade_actions():
    with open(LIB, encoding="utf-8") as f:
        order = re.search(r"export const ACTION_ORDER = \[(.*?)\]", f.read(), re.S).group(1)
    assert set(re.findall(r"'([a-z_]+)'", order)) == set(pq.ACTIONS)
