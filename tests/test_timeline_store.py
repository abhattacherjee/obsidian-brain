from contextlib import closing

import pytest

import vault_index
from timeline_store import clear_pending, delete_periods, load_rows, mark_pending, save_rows


def test_missing_index_and_table(tmp_path):
    db = str(tmp_path / "vault.db")
    assert load_rows(db, "project") == {}
    assert not (tmp_path / "vault.db").exists()
    with closing(vault_index._connect(db)):
        pass
    assert load_rows(db, "project") == {}


def test_project_scoped_rows(tmp_path):
    db = str(tmp_path / "vault.db")
    vault_index.ensure_index(str(tmp_path), [], db_path=db)
    with closing(vault_index._connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO timeline_rollups (project_key, period, level, fingerprint, status, "
            "leaf_count, prompt_version, built_at) VALUES (?, '2026-Q4', 4, '', 'pending', 6, 't1', '')",
            [("project",), ("other",)],
        )
    assert list(load_rows(db, "project")) == ["2026-Q4"]
    assert load_rows(db, "project")["2026-Q4"]["project_key"] == "project"
    assert load_rows(db, "absent") == {}


@pytest.fixture
def db(tmp_path):
    db = str(tmp_path / "vault.db")
    vault_index.ensure_index(str(tmp_path), [], db_path=db)
    return db


def _row(period, **values):
    return {
        "period": period, "level": 2, "fingerprint": "f1", "status": "ok", "line": "Old line",
        "cited": "[]", "children": "[]", "leaf_count": 2, "attempts": 0, "fail_reason": None,
        "model": "haiku", "prompt_version": "t1", "built_at": "x", "pending_since": None, **values,
    }


def test_save_replaces_a_row_in_place(db):
    save_rows(db, "project", [_row("2026-W01"), _row("2026-W02")])
    save_rows(db, "other", [_row("2026-W01", line="Other")])
    save_rows(db, "project", [_row("2026-W01", line="New line")])
    rows = load_rows(db, "project")
    assert {name: row["line"] for name, row in rows.items()} == {
        "2026-W01": "New line", "2026-W02": "Old line"}
    assert rows["2026-W01"] == {"project_key": "project", **_row("2026-W01", line="New line")}
    assert load_rows(db, "other")["2026-W01"]["line"] == "Other"


def test_delete_takes_only_the_named_periods(db):
    save_rows(db, "project", [_row("2026-W01"), _row("2026-W02")])
    save_rows(db, "other", [_row("2026-W01")])
    assert delete_periods(db, "project", ["2026-W01", "2026-W09"]) == 1
    assert list(load_rows(db, "project")) == ["2026-W02"]
    assert list(load_rows(db, "other")) == ["2026-W01"]


def test_mark_pending_sets_each_clock_once(db):
    save_rows(db, "project", [
        _row("2026-W01"),
        _row("2026-W02", status="failed", attempts=3, fail_reason="bad_line", pending_since="2026-01-01"),
    ])
    missing = [_row("2026-W02", fingerprint="f2"), _row("2026-W03")]
    mark_pending(db, "project", ["2026-W01"], missing, "2026-01-05")
    first = load_rows(db, "project")
    mark_pending(db, "project", ["2026-W01"], missing, "2026-01-06")
    assert load_rows(db, "project") == first

    stale, reset, new = (first[f"2026-W0{n}"] for n in (1, 2, 3))
    assert (stale["status"], stale["line"], stale["pending_since"]) == ("ok", "Old line", "2026-01-05")
    assert (reset["status"], reset["fingerprint"], reset["line"]) == ("pending", "f2", "")
    assert (reset["attempts"], reset["fail_reason"], reset["pending_since"]) == (0, None, "2026-01-01")
    assert (new["status"], new["line"], new["pending_since"]) == ("pending", "", "2026-01-05")

    clear_pending(db, "project", ["2026-W01"])
    rows = load_rows(db, "project")
    assert rows["2026-W01"]["pending_since"] is None and rows["2026-W01"]["line"] == "Old line"
    assert rows["2026-W03"]["pending_since"] == "2026-01-05"


@pytest.mark.parametrize("write", [
    lambda db: save_rows(db, "project", [_row("2026-W01", line="New"), _row("2026-W02", status="bad")]),
    lambda db: mark_pending(db, "project", ["2026-W03"], [_row("2026-W02", leaf_count=None)], "x"),
    lambda db: delete_periods(db, "project", ["2026-W01", object()]),
    lambda db: clear_pending(db, "project", ["2026-W01", object()]),
], ids=["save", "mark", "delete", "clear"])
def test_a_failed_write_changes_nothing(db, write):
    save_rows(db, "project", [_row("2026-W01", pending_since="2026-01-01"), _row("2026-W03")])
    before = load_rows(db, "project")
    with pytest.raises(vault_index.sqlite3.Error):
        write(db)
    assert load_rows(db, "project") == before
    save_rows(db, "project", [_row("2026-W05")])  # no lock was left behind
