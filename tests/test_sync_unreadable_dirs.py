"""Sync must distinguish an incomplete listing from evidence that a note is gone."""

import errno
import os
import shutil
import stat
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

import vault_index


def _note(vault, relative):
    path = vault / "claude-sessions" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\ntype: claude-session\ndate: 2026-04-01\nproject: proj\n"
        "title: Session\ntags:\n  - claude/session\nstatus: summarized\n---\nbody\n",
        encoding="utf-8",
    )
    return path


def _indexed(vault):
    db = vault_index.ensure_index(str(vault), ["claude-sessions"], db_path=str(vault / "test.db"))
    return closing(vault_index._connect(db))


def _sync(conn, vault):
    return vault_index._sync(conn, str(vault), ["claude-sessions"])


def _paths(conn):
    return {Path(row[0]) for row in conn.execute("SELECT path FROM notes")}


def _add_membership(conn, note):
    theme = conn.execute(
        "INSERT INTO themes (name, note_count, created_date, updated_date) "
        "VALUES ('Sessions', 1, '2026-04-01', '2026-04-01')"
    ).lastrowid
    conn.execute(
        "INSERT INTO theme_members (theme_id, note_path, similarity, added_date) "
        "VALUES (?, ?, 1.0, '2026-04-01')", (theme, str(note)),
    )
    conn.commit()
    return theme


def _assert_kept(conn, note, theme, stats):
    assert _paths(conn) == {note}
    assert conn.execute(
        "SELECT 1 FROM theme_members WHERE theme_id = ? AND note_path = ?", (theme, str(note))
    ).fetchone()
    assert stats["deleted"] == 0
    assert stats["unreadable_dirs"] == 1
    assert stats["unreadable_dir_names"] == ["claude-sessions/sub"]


def _deny_scandir(monkeypatch, *directories):
    denied = {os.fspath(d) for d in directories}
    real_scandir = os.scandir

    def scandir(path=".", *args, **kwargs):
        if not isinstance(path, int) and os.fspath(path) in denied:
            raise PermissionError(errno.EACCES, "cannot list directory", os.fspath(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(vault_index.os, "scandir", scandir)


def test_injected_scandir_error_keeps_rows_and_theme_members(tmp_vault, monkeypatch):
    note = _note(tmp_vault, "sub/note.md")
    with _indexed(tmp_vault) as conn:
        theme = _add_membership(conn, note)
        # The relocation guard would independently keep a path that exists.
        # Even a stale row must survive until a successful listing confirms deletion.
        note.unlink()
        _deny_scandir(monkeypatch, note.parent)
        _assert_kept(conn, note, theme, _sync(conn, tmp_vault))


def test_chmod_000_folder_keeps_rows(tmp_vault):
    if os.geteuid() == 0:
        pytest.skip("root can read a mode-000 directory")
    note = _note(tmp_vault, "sub/note.md")
    sub = note.parent
    with _indexed(tmp_vault) as conn:
        theme = _add_membership(conn, note)
        mode = stat.S_IMODE(sub.stat().st_mode)
        os.chmod(sub, 0)
        try:
            _assert_kept(conn, note, theme, _sync(conn, tmp_vault))
        finally:
            os.chmod(sub, mode)


def test_error_while_iterating_dir_keeps_rows(tmp_vault, monkeypatch):
    visible = _note(tmp_vault, "sub/first.md")
    missing = _note(tmp_vault, "sub/second.md")
    real_scandir = os.scandir

    def partial(entries):
        yield next(entries)
        raise OSError(errno.EIO, "iteration interrupted")

    @contextmanager
    def scandir(path=".", *args, **kwargs):
        with real_scandir(path, *args, **kwargs) as entries:
            if not isinstance(path, int) and os.fspath(path) == os.fspath(visible.parent):
                yield partial(entries)
            else:
                yield entries

    with _indexed(tmp_vault) as conn:
        missing.unlink()
        monkeypatch.setattr(vault_index.os, "scandir", scandir)
        stats = _sync(conn, tmp_vault)
        assert _paths(conn) == {visible, missing}
        assert stats["deleted"] == stats["unchanged"] == 0
        assert stats["unreadable_dir_names"] == ["claude-sessions/sub"]


def test_is_dir_error_marks_entry_unreadable(tmp_vault, monkeypatch):
    note = _note(tmp_vault, "sub/note.md")
    real_scandir = os.scandir

    class UnreadableEntry:
        path = str(note.parent)
        name = note.parent.name

        def is_dir(self, *args, **kwargs):
            raise OSError(errno.EIO, "cannot classify entry")

    @contextmanager
    def scandir(path=".", *args, **kwargs):
        with real_scandir(path, *args, **kwargs) as entries:
            if not isinstance(path, int) and os.fspath(path) == os.fspath(note.parent.parent):
                yield (UnreadableEntry() if e.path == str(note.parent) else e for e in entries)
            else:
                yield entries

    with _indexed(tmp_vault) as conn:
        note.unlink()
        monkeypatch.setattr(vault_index.os, "scandir", scandir)
        stats = _sync(conn, tmp_vault)
        assert _paths(conn) == {note}
        assert stats["unreadable_dir_names"] == ["claude-sessions/sub"]


@pytest.mark.parametrize("error", [errno.EACCES, errno.EIO], ids=["permission", "eio"])
def test_unreadable_root_keeps_rows(tmp_vault, monkeypatch, error):
    note = _note(tmp_vault, "note.md")
    real_stat = os.stat

    def fail_root_stat(path, *args, **kwargs):
        if not isinstance(path, int) and os.fspath(path) == os.fspath(note.parent):
            raise OSError(error, "cannot stat root", os.fspath(path))
        return real_stat(path, *args, **kwargs)

    with _indexed(tmp_vault) as conn:
        note.unlink()
        monkeypatch.setattr(vault_index.os, "stat", fail_root_stat)
        stats = _sync(conn, tmp_vault)
        assert _paths(conn) == {note}
        assert stats["unreadable_dirs"] == 1
        assert stats["unreadable_dir_names"] == ["claude-sessions"]


@pytest.mark.parametrize("replace_with_file", [False, True], ids=["missing", "regular-file"])
def test_missing_root_still_deletes(tmp_vault, replace_with_file):
    note = _note(tmp_vault, "sub/note.md")
    root = tmp_vault / "claude-sessions"
    with _indexed(tmp_vault) as conn:
        assert _paths(conn) == {note}
        shutil.rmtree(root)
        if replace_with_file:
            root.touch()
        stats = _sync(conn, tmp_vault)
        assert not _paths(conn)
        assert stats["deleted"] == 1
        assert stats["unreadable_dirs"] == 0
        assert stats["unreadable_dir_names"] == []


def test_readable_deleted_note_still_deleted(tmp_vault, monkeypatch):
    keep = _note(tmp_vault, "sub/keep.md")
    gone = _note(tmp_vault, "gone.md")
    with _indexed(tmp_vault) as conn:
        keep.unlink()
        gone.unlink()
        _deny_scandir(monkeypatch, keep.parent)
        stats = _sync(conn, tmp_vault)
        assert _paths(conn) == {keep}
        assert stats["deleted"] == 1


def test_sibling_prefix_not_protected(tmp_vault, monkeypatch):
    keep = _note(tmp_vault, "ab/keep.md")
    gone = _note(tmp_vault, "abc/gone.md")
    with _indexed(tmp_vault) as conn:
        keep.unlink()
        gone.unlink()
        _deny_scandir(monkeypatch, keep.parent)
        stats = _sync(conn, tmp_vault)
        assert _paths(conn) == {keep}
        assert stats["deleted"] == 1


def test_rejected_rows_deleted_even_under_unreadable(tmp_vault, monkeypatch):
    keep = _note(tmp_vault, "sub/keep.md")
    rejected = _note(tmp_vault, "sub/_rejected/x.md")
    with _indexed(tmp_vault) as conn:
        assert vault_index.index_note(str(tmp_vault / "test.db"), str(rejected))
        assert _paths(conn) == {keep, rejected}
        keep.unlink()
        _deny_scandir(monkeypatch, keep.parent)
        stats = _sync(conn, tmp_vault)
        assert _paths(conn) == {keep}
        assert stats["deleted"] == 1


def test_lister_matches_rglob(tmp_vault):
    note = _note(tmp_vault, "nested/deeper/note.md")
    _note(tmp_vault, ".hidden/note.md")
    _note(tmp_vault, "_rejected/x.md")
    root = tmp_vault / "claude-sessions"
    (root / "linked.md").symlink_to(note)
    (root / "linked-dir").symlink_to(note.parent, target_is_directory=True)
    # rglob also listed a directory named x.md, which used to fail parsing as malformed.
    _note(tmp_vault, "x.md/inside.md")
    (root / "ignore.txt").touch()
    # A vault reached through a symlink must keep that spelling in its DB keys too.
    alias = tmp_vault / "alias"
    alias.symlink_to(root, target_is_directory=True)
    for scan_root in (root, alias):
        files, unreadable = vault_index._list_md_files(scan_root)
        assert [str(p) for p in files] == sorted(
            str(p) for p in scan_root.rglob("*.md")
            if p.is_file() and "_rejected" not in p.relative_to(scan_root).parts
        )
        assert unreadable == []


def test_stat_race_counted(tmp_vault, monkeypatch):
    note = _note(tmp_vault, "stale`name.md")
    other = _note(tmp_vault, "unchanged.md")
    real_stat = Path.stat

    def fail_note_stat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(note):
            raise OSError(errno.EIO, "cannot stat listed note")
        return real_stat(path, *args, **kwargs)

    with _indexed(tmp_vault) as conn:
        listed = list(note.parent.rglob("*.md"))
        monkeypatch.setattr(Path, "stat", fail_note_stat)
        stats = _sync(conn, tmp_vault)
        assert stats["malformed"] == 1
        assert stats["malformed_files"] == [{"file": "stale�name.md", "reason": "unreadable"}]
        assert stats["skipped"] == stats["unchanged"] + stats["malformed"] == 2
        assert sum(stats[k] for k in ("inserted", "unchanged", "malformed", "excluded")) == len(listed)
        assert _paths(conn) == {note, other}


@pytest.mark.parametrize("corrupt_db", [False, True], ids=["normal", "corrupt-db"])
def test_ensure_index_reports_unreadable_on_stderr(tmp_vault, monkeypatch, capsys, corrupt_db):
    note = _note(tmp_vault, "sub/note.md")
    db = tmp_vault / "test.db"
    if corrupt_db:
        db.write_bytes(b"corrupt database")
    _deny_scandir(monkeypatch, note.parent)
    assert vault_index.ensure_index(str(tmp_vault), ["claude-sessions"], db_path=str(db)) == str(db)
    lines = [line for line in capsys.readouterr().err.splitlines() if "could not be read" in line]
    assert lines == ["[vault-index] 1 folder(s) could not be read: claude-sessions/sub"]


def test_unreadable_dir_names_capped(tmp_vault, monkeypatch):
    cap = vault_index._MALFORMED_FILES_CAP
    dirs = [_note(tmp_vault, f"par`ent/sub\n{i}/note.md").parent for i in range(cap + 3)]
    with _indexed(tmp_vault) as conn:
        _deny_scandir(monkeypatch, *dirs)
        stats = _sync(conn, tmp_vault)
        assert stats["unreadable_dirs"] == len(dirs)
        names = stats["unreadable_dir_names"]
        assert len(names) == len(set(names)) == cap
        assert set(names) <= {f"claude-sessions/par�ent/sub�{i}" for i in range(len(dirs))}


def test_duplicate_roots_count_unreadable_dir_once(tmp_vault, monkeypatch):
    note = _note(tmp_vault, "sub/note.md")
    with _indexed(tmp_vault) as conn:
        _deny_scandir(monkeypatch, note.parent)
        stats = vault_index._sync(conn, str(tmp_vault), ["claude-sessions", "claude-sessions"])
        assert stats["unreadable_dirs"] == 1
        assert stats["unreadable_dir_names"] == ["claude-sessions/sub"]


@pytest.mark.parametrize("is_root", [False, True], ids=["subdir", "root-after-stat"])
@pytest.mark.parametrize("error", [errno.ENOENT, errno.ENOTDIR], ids=["missing", "not-a-dir"])
def test_directory_vanishes_during_scan(tmp_vault, monkeypatch, is_root, error):
    note = _note(tmp_vault, "sub/note.md")
    root = tmp_vault / "claude-sessions"
    vanished = root if is_root else note.parent
    real_scandir = os.scandir

    def scandir(path=".", *args, **kwargs):
        if not isinstance(path, int) and os.fspath(path) == os.fspath(vanished):
            raise OSError(error, "directory vanished")
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(vault_index.os, "scandir", scandir)
    assert vault_index._list_md_files(root) == ([], [root] if is_root else [])


def test_outside_root_report_uses_sanitized_basename(tmp_vault, monkeypatch):
    outside = tmp_vault / "outside`root"
    outside.mkdir()
    with _indexed(tmp_vault) as conn:
        _deny_scandir(monkeypatch, outside)
        stats = vault_index._sync(conn, str(tmp_vault / "claude-insights"), [str(outside)])
        assert stats["unreadable_dir_names"] == ["outside�root"]
