"""A user-given game name ("GTA 6") wins over the model's guess from the picture."""
import pytest

from silentshorts.selection.game_pin import fix_title, prompt_rule


@pytest.mark.parametrize("title,fixed", [
    ("GTA 5 cops lost their minds", "GTA 6 cops lost their minds"),
    ("gta v heist gone wrong", "GTA 6 heist gone wrong"),
    ("This GTA5 glitch is insane", "This GTA 6 glitch is insane"),
    ("Grand Theft Auto V chaos", "GTA 6 chaos"),
    ("GTAV and GTA5 mods", "GTA 6 and GTA 6 mods"),
    ("GTA VI is finally here", "GTA 6 is finally here"),  # same entry: the exact given spelling
    ("Grand Theft Auto 6 car chase", "GTA 6 car chase"),
])
def test_entries_of_the_franchise_become_the_pinned_name(title, fixed):
    assert fix_title(title, "GTA 6") == fixed


@pytest.mark.parametrize("title", [
    "Playing GTA I found a glitch",
    "GTA Vice City nostalgia",
    "GTA vs real life",
    "GTA 2024 recap",
    "GTA 4K graphics",
    "GTA 6 cops lost their minds",
    "RDR2 horse moment",  # another franchise
    "Minecraft speedrun fail",
    "Best stream moment",
])
def test_titles_without_a_wrong_entry_are_left_alone(title):
    assert fix_title(title, "GTA 6") == title


@pytest.mark.parametrize("title", ["GTA 6 makes GTA 5 look old", "GTAV vs GTA IV physics"])
def test_comparisons_of_two_entries_are_kept(title):
    assert fix_title(title, "GTA 6") == title


def test_other_franchises_in_the_table():
    assert fix_title("Red Dead Redemption 1 ending", "RDR2") == "RDR2 ending"
    assert fix_title("FIFA 23 goal of the year", "EA FC 25") == "EA FC 25 goal of the year"


@pytest.mark.parametrize("game", [None, "", "   ", "Minecraft", "GTA"])
def test_no_game_or_unknown_game_leaves_title(game):
    assert fix_title("GTA 5 cops", game) == "GTA 5 cops"


def test_odd_title_passes_through():
    assert fix_title(None, "GTA 6") is None
    assert fix_title("", "GTA 6") == ""


def test_prompt_rule_names_the_game_on_one_line():
    rule = prompt_rule("  GTA\n 6 ")
    assert '"GTA 6"' in rule and "\n" not in rule
    assert prompt_rule("") == "" and prompt_rule(None) == ""
