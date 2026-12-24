import ast
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

import timeline
import timeline_cli
import timeline_store
import vault_index


WRITES = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}


def _violations(events, *, may_write=False):
    """Reads and writes the timeline must not make; only a build and forget may write."""
    return [
        (op, table, column)
        for op, table, column, syncing in events
        if not syncing and (
            (op in WRITES and not (may_write and table == "timeline_rollups")) or (
                op == sqlite3.SQLITE_READ and table != "timeline_rollups"
                and not (table == "notes" and column in vault_index.TIMELINE_COLUMNS)
            )
        )
    ]


def test_timeline_does_not_read_activation_or_write(tmp_path, monkeypatch):
    notes = tmp_path / "sessions"
    notes.mkdir()
    for i in range(6):
        (notes / f"test-{i}.md").write_text(
            "---\ntype: claude-session\nproject: test\ndate: 2026-12-01\n---\n"
            f"## Summary\n\nSession {i}.\n", encoding="utf-8",
        )
    db = str(tmp_path / "index.db")
    original_ro, original_rw = vault_index.connect_read_only, vault_index._connect
    original_sync = vault_index.ensure_index
    events = []
    syncing = False

    def authorize(op, table, column, database, source):
        events.append((op, table, column, syncing))
        return sqlite3.SQLITE_OK

    def watched(connect):
        def open_db(path):
            conn = connect(path)
            conn.set_authorizer(authorize)
            return conn
        return open_db

    def sync(*args, **kwargs):
        nonlocal syncing
        syncing = True
        try:
            return original_sync(*args, **kwargs)
        finally:
            syncing = False

    monkeypatch.setattr(vault_index, "connect_read_only", watched(original_ro))
    monkeypatch.setattr(vault_index, "_connect", watched(original_rw))
    monkeypatch.setattr(vault_index, "ensure_index", sync)
    sync(str(tmp_path), ["sessions"], db_path=db)
    # An incremental update reads the prior importance value.
    with closing(original_rw(db)) as conn, conn:
        conn.execute("UPDATE notes SET mtime = -1")
    sync(str(tmp_path), ["sessions"], db_path=db)

    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: {
        "timeline_enabled": True, "timeline_lines": 40,
    })
    assert "6 sessions" in timeline_cli.run_show("test", today=date(2026, 12, 1), db_path=db)
    assert "6 sessions" in timeline.render(db, "test", today=date(2026, 12, 1))
    assert (sqlite3.SQLITE_READ, "notes", "importance", True) in events
    assert (sqlite3.SQLITE_READ, "notes", "body", False) in events
    assert (sqlite3.SQLITE_READ, "timeline_rollups", "period", False) in events
    assert not _violations(events)
    assert not set(vault_index.TIMELINE_COLUMNS) & {"*", "importance", "activation", "access_count"}
    with closing(original_ro(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM access_log").fetchone() == (0,)

    config = {
        "vault_path": str(tmp_path), "sessions_folder": "sessions", "timeline_enabled": True,
        "timeline_lines": 1, "timeline_max_calls": 8,
    }
    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: config)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(timeline, "_run_llm", lambda *args: (
        '[{"period": "2026-12-01", "line": "Built.", "cite": ["s1"]}]', None))
    for run, expected in [
        (lambda: timeline_cli.run_build("test", today=date(2026, 12, 10), db_path=db), '"built": 1'),
        (lambda: str(timeline_cli.run_forget("test", "2026-12-01", db_path=db)), "1"),
    ]:
        events.clear()
        assert expected in run()
        assert any(op in WRITES and table == "timeline_rollups" for op, table, _, _ in events)
        assert not _violations(events, may_write=True)


@pytest.mark.parametrize("op,table,column", [
    (sqlite3.SQLITE_READ, "notes", "importance"),
    (sqlite3.SQLITE_READ, "access_log", "id"),
    (sqlite3.SQLITE_UPDATE, "timeline_rollups", "line"),
])
def test_runtime_guard_detects_disallowed_access(op, table, column):
    assert _violations([(op, table, column, False)]) == [(op, table, column)]


@pytest.mark.parametrize("op,table,column", [
    (sqlite3.SQLITE_READ, "access_log", "id"),
    (sqlite3.SQLITE_UPDATE, "notes", "status"),
    (sqlite3.SQLITE_INSERT, "access_log", None),
])
def test_a_build_may_write_only_the_rollup_table(op, table, column):
    allowed = (sqlite3.SQLITE_UPDATE, "timeline_rollups", "line", False)
    assert _violations([allowed, (op, table, column, False)], may_write=True) == [(op, table, column)]


def test_the_timeline_and_store_use_patchable_connection_factories():
    for module in (timeline, timeline_store):
        source = Path(module.__file__).read_text()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                assert all(alias.name != "sqlite3" for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {"sqlite3", "timeline_store"}
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert not (
                    node.func.attr == "connect"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "sqlite3"
                )
