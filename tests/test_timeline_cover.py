from collections import Counter
from datetime import date, timedelta

import pytest

from timeline import Leaf, build_tree, fit_cover

TODAY = date(2026, 12, 1)


def leaves(counts):
    return [
        Leaf(f"{day}-{number}.md", date.fromisoformat(day), "", "")
        for day, count in counts.items()
        for number in range(count)
    ]


@pytest.mark.parametrize(("budget", "expected"), [
    (8, ["2026-Q2", "2026-Q3", "2026-10", "2026-W46", "2026-W48",
         "2026-11-30-0", "2026-12-01-0", "2026-12-01-1"]),
    (10, ["2026-05", "2026-W32", "2026-08-20-0", "2026-W42",
          "2026-11-10", "2026-11-25-0", "2026-11-27", "2026-11-30-0",
          "2026-12-01-0", "2026-12-01-1"]),
])
def test_worked_cover(budget, expected):
    history = leaves({
        "2026-05-12": 4, "2026-08-05": 2, "2026-08-20": 1,
        "2026-10-14": 1, "2026-10-15": 1, "2026-11-10": 2,
        "2026-11-25": 1, "2026-11-27": 3, "2026-11-30": 1, "2026-12-01": 2,
    })
    assert [line.label for line in fit_cover(build_tree(history), budget, TODAY)] == expected


@pytest.mark.parametrize(("budget", "expected"), [
    (3, ["2026-10", "2026-11-30", "2026-12-01-0"]),
    (4, ["2026-10", "2026-11-30-0", "2026-11-30-1", "2026-12-01-0"]),
])
def test_refill_picks_newest_within_budget(budget, expected):
    history = leaves({"2026-10-14": 1, "2026-10-22": 1, "2026-11-30": 2, "2026-12-01": 1})
    assert [line.label for line in fit_cover(build_tree(history), budget, TODAY)] == expected


@pytest.mark.parametrize("history", [
    [Leaf(f"recent-{i}.md", TODAY - timedelta(days=i % 14), "", "") for i in range(96)],
    [Leaf(f"old-{i}.md", TODAY - timedelta(days=i * 17), "", "") for i in range(323)],
    [Leaf(f"today-{i}.md", TODAY, "", "") for i in range(41)],
])
def test_fit_invariants(history):
    for budget in (1, 8, 40, 100):
        cover = fit_cover(build_tree(history), budget, TODAY)
        assert Counter(leaf for node in cover for leaf in node.leaves) == Counter(history)
        assert len(cover) <= budget
        levels = [node.level for node in cover if len(node.leaves) > 1 and node.level >= 0]
        assert levels == sorted(levels, reverse=True)
        assert cover == fit_cover(build_tree(reversed(history)), budget, TODAY)


def test_all_sessions_today_use_overflow_even_without_alpha():
    history = leaves({"2026-12-01": 41})
    cover = fit_cover(build_tree(history), 40, TODAY)
    assert len(cover) == 40
    assert len(cover[0].children) == 2
    assert cover[0].label == "earlier"


def test_quarter_needs_its_months_and_weeks_but_no_days():
    from timeline import needed_periods

    history = [
        Leaf(f"note-{index}.md", date.fromisoformat(day), "A summary", "A summary")
        for index, day in enumerate([
            "2026-04-07", "2026-04-07", "2026-04-15", "2026-04-15",
            "2026-05-12", "2026-05-12", "2026-05-20", "2026-05-20",
        ])
    ]
    nodes = fit_cover(build_tree(history), 1, TODAY)
    assert {node.label for node in needed_periods(nodes)} == {
        "2026-Q2", "2026-04", "2026-05", "2026-W15", "2026-W16", "2026-W20", "2026-W21",
    }
