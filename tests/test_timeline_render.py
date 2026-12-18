from contextlib import closing
from datetime import date

import pytest

import timeline
import vault_index
from obsidian_utils import RAW_SUMMARY_MARKER

TODAY = date(2026, 12, 1)


@pytest.fixture
def db(tmp_path, monkeypatch):
    db = str(tmp_path / "index.db")
    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: {
        "timeline_enabled": True, "timeline_lines": 4,
    })
    vault_index.ensure_index(str(tmp_path), [], db_path=db)
    with closing(vault_index._connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO notes (path, date, type, project, body, mtime, status) "
            "VALUES (?, ?, 'claude-session', ?, ?, 0, 'summarized')",
            [
                (f"/notes/session-{i}.md", day, project, body)
                for i, day, project, body in [
                    (0, "2026-12-01", "Project", f"## Summary\n\n{RAW_SUMMARY_MARKER}"),
                    (1, "2026-12-01", "project", "## Summary\n\n" + "word " * 30 + "."),
                    (2, "2026-11-21", "project", "## Summary\n\nNewest sentence. Another."),
                    (3, "2026-11-20", "project", "## Summary\n\nEarlier sentence."),
                    (4, "2026-11-19", "project", "## Summary\n\nEarlier sentence."),
                    (5, "2026-11-19", "project", "x" * 6100 + "\n## Summary\n\nRead the full body."),
                    (6, "2026-11-19", "other", "## Summary\n\nOther project."),
                ]
            ],
        )
    return db


def _add_row(db, status, fingerprint):
    with closing(vault_index._connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO timeline_rollups (project_key, period, level, fingerprint, status, line, "
            "leaf_count, prompt_version, built_at, cited) VALUES ('project', '2026-W47', 2, ?, ?, ?, 4, 't1', '', ?)",
            (fingerprint, status, "Stored line", '["session-2"]'),
        )


@pytest.mark.parametrize(("status", "matching", "expected"), [
    ("ok", True, "Stored line"),
    ("ok", False, "Stored line (stale)"),
    ("failed", True, "Newest sentence. (+3 more, rollup pending)"),
    ("pending", True, "Newest sentence. (+3 more, rollup pending)"),
    (None, False, "Newest sentence. (+3 more, rollup pending)"),
])
def test_render_row_states(db, status, matching, expected):
    leaves = timeline.load_leaves(db, "PROJECT")
    assert len(leaves) == 6
    assert any(leaf.summary == "Read the full body." for leaf in leaves)
    week = next(p for p in timeline.fit_cover(timeline.build_tree(leaves), 3, TODAY) if p.level == 2)
    if status:
        _add_row(db, status, week.fingerprint if matching else "old")
    output = timeline.render(db, "Project", today=TODAY, budget=3)
    assert output == timeline.render(db, "project", today=TODAY, budget=3)
    lines = output.splitlines()
    assert len([line for line in lines if line.startswith("- ")]) == 3
    assert lines[1].endswith(" — " + expected)
    assert "[[" not in lines[1]
    assert lines[2].endswith("(not summarized yet) [[session-0]]")
    assert lines[3].count("[[") == 1
    summary = lines[3].split(" — ", 1)[1].split(" [[", 1)[0]
    assert summary == ("word " * 28).rstrip() + "…"
    assert ("rollups pending" in output) == (status != "ok" or not matching)
    assert "/recall --zoom" not in output


def test_all_empty_period_and_missing_inputs(db, tmp_path, monkeypatch):
    with closing(vault_index._connect(db)) as conn, conn:
        conn.execute("UPDATE notes SET body = ? WHERE date < '2026-12-01'", (RAW_SUMMARY_MARKER,))
    assert "4 sessions — not summarized yet" in timeline.render(db, "project", today=TODAY, budget=3)
    with closing(vault_index._connect(db)) as conn, conn:
        conn.execute("DELETE FROM notes WHERE path = '/notes/session-5.md'")
    assert timeline.render(db, "project", today=TODAY) == ""
    assert timeline.render(str(tmp_path / "absent.db"), "project") == ""
    with closing(vault_index._connect(db)) as conn, conn:
        conn.execute("DROP TABLE timeline_rollups")
    assert timeline.render(db, "project") == ""


def test_render_fails_open_on_unexpected_error(db, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("forced error")

    monkeypatch.setattr(timeline, "load_leaves", fail)
    assert timeline.render(db, "project") == ""


def test_disabled_render_does_not_read_index(db, monkeypatch):
    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: {
        "timeline_enabled": False, "timeline_lines": 40,
    })

    def unexpected_read(*args, **kwargs):
        pytest.fail("disabled render read the index")

    monkeypatch.setattr(vault_index, "connect_read_only", unexpected_read)
    assert timeline.render(db, "project") == ""


def test_leaf_text_ignores_non_summary_edits():
    body = "## Summary\n\nOne result.\n\n## Key Decisions\n\n- Picked A\n- Picked B\n- Skipped C"
    leaf = timeline._leaf("note.md", TODAY, body)
    assert leaf.text == "One result. Decisions: Picked A; Picked B"
    assert leaf.fingerprint == timeline._leaf(
        "note.md", TODAY, body + "\n\n## Next Steps\n\n- [x] Done"
    ).fingerprint


def test_old_failure_is_missing_and_status_reports_pending_age(db, monkeypatch):
    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: {
        "timeline_enabled": True, "timeline_lines": 3,
    })
    monkeypatch.setattr(timeline, "date", FixedDate)
    _add_row(db, "failed", "old")
    assert "missing: 1" in timeline.status(db, "project")
    with closing(vault_index._connect(db)) as conn, conn:
        conn.execute("UPDATE timeline_rollups SET status = 'pending', pending_since = '2026-11-29'")
        conn.execute(
            "INSERT INTO timeline_rollups (project_key, period, level, fingerprint, status, "
            "leaf_count, prompt_version, built_at) VALUES ('project', '2000-Q1', 4, 'x', 'ok', 6, 't1', '')"
        )
    report = timeline.status(db, "project")
    assert "pending: 1" in report
    assert "oldest pending: 2026-11-29" in report
    assert "orphan rows: 1" in report


class FixedDate(date):
    @classmethod
    def today(cls):
        return TODAY


def test_nested_snapshots_do_not_spend_period_lines(db):
    output = timeline.render(
        db, "project", today=TODAY, budget=3,
        snapshot_rows={"session-1": ("  - ↳ 12:02:01 An indexed snapshot",)},
    )
    assert "  - ↳ 12:02:01 An indexed snapshot" in output.splitlines()
    assert sum(line.startswith("- ") for line in output.splitlines()) == 3


def test_rollup_rows_do_not_change_the_cover(db):
    before = timeline.render(db, "project", today=TODAY, budget=3)
    _add_row(db, "ok", "stale")
    after = timeline.render(db, "project", today=TODAY, budget=3)

    def labels(text):
        return [line.split(" — ", 1)[0] for line in text.splitlines() if line.startswith("- ")]

    assert labels(before) == labels(after) == [
        "- 2026-W47 (Nov 16–22) · 4 sessions",
        "- 2026-12-01",
        "- 2026-12-01",
    ]
    assert before != after
