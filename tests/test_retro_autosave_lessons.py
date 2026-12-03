"""Auto-filed retro improvements reach the lessons corpus and rollup (#516)."""
from __future__ import annotations

import pytest

import lessons_corpus
import lessons_verify
import obsidian_utils
import retro_rollup
import retro_trace
from test_retro_rollup import fake_haiku, note, run, state_of
from test_retro_trace import make_note


INSIGHTS = "claude-insights"
ITEMS = [
    "Add a rollup regression test RULE-A",
    "Read trace results before reporting success RULE-B",
    "Refresh tracking labels after filing RULE-C",
]
AUTO_NOTE = (
    "---\n"
    "type: claude-retro\n"
    "date: 2026-12-02\n"
    "project: obsidian-brain\n"
    "tags: [claude/retro]\n"
    "---\n\n"
    "# Session Retrospective: obsidian-brain (2026-12-02)\n\n"
    "## What Went Well\n"
    "- The retro note saved successfully.\n\n"
    "## What Didn't Work\n"
    "- The first test missed the rollup step.\n\n"
    "## Key Learnings\n"
    "- Follow improvements through to lessons state.\n\n"
    "## Process Improvements\n"
    + "".join(f"- [ ] {item}\n" for item in ITEMS)
)


def test_auto_filed_improvements_reach_lessons_state(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    state = tmp_path / "state"
    folder = vault / INSIGHTS
    folder.mkdir(parents=True)
    path = make_note(folder, AUTO_NOTE).rename(folder / "2026-12-02-retro-a516.md")
    issue = "abhattacherjee/obsidian-brain#999"
    reason = "needs owner approval"
    result = retro_trace.apply_traces(str(vault), str(path.relative_to(vault)), [
        {"item": 1, "kind": "issue", "ref": issue},
        {"item": 2, "kind": "memory", "stem": "feedback_x", "note": "new"},
        {"item": 3, "kind": "skipped", "reason": reason},
    ])
    assert result == {"written": True, "untraced": 0, "tracked_issues": [issue]}

    items, skipped = lessons_corpus.load_items(str(vault), INSIGHTS)
    assert skipped == []
    assert [(item["note"], item["date"], item["project"]) for item in items] == [
        (path.stem, "2026-12-02", "obsidian-brain"),
    ] * 3
    assert [(item["text"], item["checked"], item["trace"]) for item in items] == [
        (ITEMS[0], False, {"kind": "issue", "ref": issue,
                           "url": "https://github.com/abhattacherjee/obsidian-brain/issues/999"}),
        (ITEMS[1], True, {"kind": "memory", "stem": "feedback_x", "note": "new"}),
        (ITEMS[2], True, {"kind": "skipped", "reason": reason}),
    ]

    # Rollup persists member keys for lessons that recur across retro notes.
    prior = note(vault, "2026-12-01-retro-b516.md", "2026-12-01", "obsidian-brain", ITEMS)
    monkeypatch.setattr(obsidian_utils, "load_config", lambda: {})
    monkeypatch.setattr(lessons_verify, "run_haiku", lambda p, timeouts=(120, 240): fake_haiku(p))
    monkeypatch.setattr(retro_rollup, "_run_gh", lambda args: pytest.fail("gh called"))
    base = ["--vault", str(vault), "--insights-folder", INSIGHTS, "--state-dir", str(state)]
    assert run(base, "update", "--note", str(path)) == 0

    saved = state_of(state)
    assert saved["totals"]["items"] == 6
    assert {frozenset(lesson["members"]) for lesson in saved["lessons"].values()} == {
        frozenset((item["key"], lessons_corpus.item_key(prior.stem, item["text"])))
        for item in items
    }


def test_untraced_improvement_reaches_lessons_corpus(tmp_path):
    vault = tmp_path / "vault"
    text = "Check open issues before filing"
    path = note(vault, "2026-12-02-retro-c516.md", "2026-12-02", "obsidian-brain", [text])

    items, skipped = lessons_corpus.load_items(str(vault), INSIGHTS)

    assert skipped == []
    assert [(item["note"], item["text"], item["checked"], item["trace"]) for item in items] == [
        (path.stem, text, False, None),
    ]
