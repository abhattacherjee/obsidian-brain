from dataclasses import replace
from datetime import date

import pytest

import timeline
from timeline import Leaf, build_tree

FIRST = Leaf("2026-04-07-first.md", date(2026, 4, 7), "Shipped", "Shipped")
SAME_WEEK = Leaf("2026-04-09-second.md", date(2026, 4, 9), "Checked", "Checked")
SAME_MONTH = Leaf("2026-04-15-third.md", date(2026, 4, 15), "", "")
SAME_QUARTER = Leaf("2026-05-14-fourth.md", date(2026, 5, 14), "Fixed", "Fixed")
HISTORY = [FIRST, SAME_WEEK, SAME_MONTH, SAME_QUARTER]


def fingerprints(history):
    result = {}

    def visit(nodes):
        for node in nodes:
            if node.level > 0:
                result[node.label] = node.fingerprint
                visit(node.children)

    visit(build_tree(history))
    return result


@pytest.mark.parametrize("replacement", [
    replace(FIRST, summary="A new summary", text="A new summary"),
    replace(FIRST, path="renamed.md"),
    None,
])
def test_only_changed_ancestors(replacement):
    before = fingerprints(HISTORY)
    after = fingerprints(([] if replacement is None else [replacement]) + HISTORY[1:])
    assert {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)} == {
        "2026-04-07", "2026-W15", "2026-04", "2026-Q2",
    }


def test_day_is_part_of_the_fingerprint():
    after = fingerprints([replace(FIRST, day=date(2026, 4, 8)), *HISTORY[1:]])
    before = fingerprints(HISTORY)
    assert {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)} == {
        "2026-04-07", "2026-04-08", "2026-W15", "2026-04", "2026-Q2",
    }


def test_empty_text_leaf_still_changes_ancestors():
    before = fingerprints(HISTORY)
    after = fingerprints([*HISTORY, replace(FIRST, path="raw.md", summary="", text="")])
    assert {key for key in before if before[key] != after[key]} == {
        "2026-04-07", "2026-W15", "2026-04", "2026-Q2",
    }


def test_prompt_version_rekeys_every_period(monkeypatch):
    before = fingerprints(HISTORY)
    monkeypatch.setattr(timeline, "PROMPT_VERSION", "t2")
    after = fingerprints(HISTORY)
    assert before.keys() == after.keys()
    assert all(before[key] != after[key] for key in before)
