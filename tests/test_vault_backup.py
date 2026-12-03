"""Tests for hooks/vault_backup.py (#356).

No test runs real restic, B2 or Discord: a fake `restic` on PATH keeps snapshots in a
temp dir, and a stub notifier logs its argv and environment.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

import vault_backup

REPO = Path(__file__).resolve().parent.parent
PASSWORD = "fake-restic-password-for-tests"

FAKE_RESTIC = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import json, os, shutil, sqlite3, sys, time
    here = os.path.dirname(os.path.abspath(__file__))
    cfg = json.load(open(os.path.join(here, "fake.json")))
    args = sys.argv[1:]
    with open(os.path.join(here, "calls.jsonl"), "a") as fh:
        fh.write(json.dumps({"argv": args, "env": sorted(os.environ), "pid": os.getpid(),
                             "password": os.environ.get("RESTIC_PASSWORD")}) + "\n")
    rest = list(args)
    while rest and rest[0].startswith("--"):
        rest = rest[2:] if rest[0] == "--retry-lock" else rest[1:]
    cmd = rest[0]
    time.sleep(cfg.get("sleep", {}).get(cmd, 0))
    rc = cfg.get("rc", {}).get(cmd, 0)
    store = os.path.join(here, "store")
    if cmd == "backup" and rc in (0, 3):
        snap = os.path.join(store, "snap")
        shutil.rmtree(snap, ignore_errors=True)
        for src in [a for a in rest[1:] if a.startswith("/")]:
            dst = os.path.join(snap, src.lstrip("/"))
            if os.path.isdir(src):
                shutil.copytree(src, dst)
            elif os.path.isfile(src):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
        print(json.dumps({"message_type": "summary", "data_added": 10}))
    elif cmd == "snapshots":
        print(cfg.get("snapshots_out", json.dumps([{"time": cfg.get("snap_time", "2026-12-02T05:45:01.123456789Z")}])))
    elif cmd == "stats":
        print(json.dumps(cfg.get("stats", {"total_size": 123, "compression_ratio": 1.5})))
    elif cmd == "restore" and rc == 0:
        target = rest[rest.index("--target") + 1]
        shutil.copytree(os.path.join(store, "snap"), target, dirs_exist_ok=True)
        edit = cfg.get("restore_edit", {})
        for rel in edit.get("delete", []):
            p = os.path.join(target, rel)
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
        for rel, text in edit.get("write", {}).items():
            open(os.path.join(target, rel), "w").write(text)
        for rel, sql in edit.get("sql", []):
            c = sqlite3.connect(os.path.join(target, rel)); c.execute(sql); c.commit(); c.close()
    sys.exit(rc)
''').lstrip()

STUB_NOTIFY = textwrap.dedent(r'''
    import json, os, sys
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "notify-calls.jsonl"), "a") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ)}) + "\n")
    extra = os.path.join(here, "notify-log-line")
    if os.path.exists(extra):
        with open(os.path.join(here, "notify.err.log"), "a") as fh:
            fh.write(open(extra).read())
    sys.exit(int(open(os.path.join(here, "notify-rc")).read()) if os.path.exists(os.path.join(here, "notify-rc")) else 0)
''').lstrip()


def _make_db(path: Path, access=50, themes=5, members=20) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, path TEXT)")
    conn.execute("CREATE TABLE access_log (id INTEGER PRIMARY KEY, note_path TEXT)")
    conn.execute("CREATE TABLE themes (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("CREATE TABLE theme_members (theme_id INTEGER, note_path TEXT)")
    conn.executemany("INSERT INTO notes (path) VALUES (?)", [(f"n{i}",) for i in range(10)])
    conn.executemany("INSERT INTO access_log (note_path) VALUES (?)", [(f"n{i}",) for i in range(access)])
    conn.executemany("INSERT INTO themes (name) VALUES (?)", [(f"t{i}",) for i in range(themes)])
    conn.executemany("INSERT INTO theme_members VALUES (1, ?)", [(f"n{i}",) for i in range(members)])
    conn.commit()
    conn.close()


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.home = tmp / "backup-home"
        self.vault = tmp / "vault"
        self.db = tmp / "live.db"
        self.envfile = tmp / "restic.env"
        self.config = tmp / "config.json"
        self.fake = {}

    @property
    def status(self) -> dict:
        return json.loads((self.home / "backup-status.json").read_text())

    def set_fake(self, **kw) -> None:
        self.fake.update(kw)
        (self.bin / "fake.json").write_text(json.dumps(self.fake))

    def calls(self) -> list:
        path = self.bin / "calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def notices(self) -> list:
        path = self.bin / "notify-calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def log(self, name="backup.err.log") -> str:
        path = self.home / name
        return path.read_text() if path.exists() else ""

    def restored(self, live: Path) -> str:
        return str(live).lstrip("/")


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    e.bin.mkdir()
    restic = e.bin / "restic"
    restic.write_text(f"#!{sys.executable}\n" + FAKE_RESTIC.split("\n", 1)[1])
    restic.chmod(0o755)
    (e.bin / "notify.py").write_text(STUB_NOTIFY)
    e.set_fake()
    e.vault.mkdir()
    old = time.time() - 3 * 86400
    for i in range(12):
        sub = e.vault / ("claude-sessions" if i % 2 else "claude-insights")
        sub.mkdir(exist_ok=True)
        note = sub / f"note-{i:02d}.md"
        note.write_text(f"# note {i}\nbody {i}\n")
        os.utime(note, (old, old))
    (e.vault / ".obsidian").mkdir()
    (e.vault / ".obsidian" / "ignored.md").write_text("not a note")
    _make_db(e.db)
    e.envfile.write_text(f"export RESTIC_REPOSITORY=/fake/repo\nexport RESTIC_PASSWORD='{PASSWORD}'\n"
                         "B2_ACCOUNT_ID=fake-id\nB2_ACCOUNT_KEY=fake-key\n")
    e.envfile.chmod(0o600)
    e.config.write_text(json.dumps({"vault_path": str(e.vault)}))
    for var, value in {
        "OBSIDIAN_BRAIN_BACKUP_HOME": e.home, "OBSIDIAN_BRAIN_BACKUP_ENV": e.envfile,
        "OBSIDIAN_BRAIN_RESTIC_NOTIFY": e.bin / "notify.py",
        "OBSIDIAN_BRAIN_RESTIC_NOTIFY_LOG": e.bin / "notify.err.log",
        "OBSIDIAN_BRAIN_CONFIG": e.config, "OBSIDIAN_BRAIN_DB": e.db,
        "PATH": f"{e.bin}{os.pathsep}{os.environ['PATH']}",
    }.items():
        monkeypatch.setenv(var, str(value))
    monkeypatch.setenv("RESTIC_RUN_SOURCE", "manual")
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))  # drill scratch stays in tmp_path
    for var in ("OBSIDIAN_BRAIN_BACKUP_MAX_AGE_HOURS", "OBSIDIAN_BRAIN_BACKUP_RESTIC_LIMIT_S",
                "OBSIDIAN_BRAIN_BACKUP_LOCK_WAIT_S"):
        monkeypatch.delenv(var, raising=False)
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    yield e
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def _now_restic() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime())


def _backup_then_drill(env: Env) -> int:
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    return vault_backup.main(["drill"])


# --- backup ---------------------------------------------------------------------------


def test_backup_success_keeps_credentials_away_from_the_notifier(env):
    assert vault_backup.main(["backup"]) == 0
    meta = json.loads((env.home / "dump" / "backup-meta.json").read_text())
    assert meta["rows"] == {"notes": 10, "access_log": 50, "themes": 5, "theme_members": 20}
    assert meta["md_count"] == 12
    assert len(meta["samples"]) == 5
    assert (env.home / "dump" / "vault-index.db").is_file()
    assert not (env.home / "dump" / "vault-index.db.tmp").exists()
    assert env.status["lastSnapshotEpoch"] == int(vault_backup.parse_restic_time("2026-12-02T05:45:01Z"))

    calls = env.calls()
    cmds = [c["argv"] for c in calls]
    for argv, command in zip(cmds[:2], ("backup", "forget")):
        index = argv.index(command)
        assert argv[:index][-2:] == ["--retry-lock", "10m"]
    assert cmds[0][cmds[0].index("backup"):][:3] == ["backup", "--host", "obsidian-brain"]
    assert str(env.vault) in cmds[0] and str(env.config) in cmds[0]
    assert str(env.vault / ".obsidian" / "workspace*.json") in cmds[0]
    assert "forget" in cmds[1] and "--prune" in cmds[1]
    assert cmds[1][cmds[1].index("--keep-daily"):cmds[1].index("--prune")] == list(vault_backup.RETENTION)
    for argv in cmds:
        assert "--host" in argv or "stats" in argv
        if "snapshots" in argv or "stats" in argv:
            assert "--no-lock" in argv
        if any(command in argv for command in ("snapshots", "stats", "restore")):
            assert "--retry-lock" not in argv
    assert all(c["password"] == PASSWORD for c in calls)
    # restic gets the pass-through keys and the credentials, nothing else from this process.
    assert not [k for c in calls for k in c["env"] if k.startswith("OBSIDIAN_BRAIN_")]

    (notice,) = env.notices()
    argv = notice["argv"]
    assert argv[argv.index("--outcome") + 1] == "success"
    assert argv[argv.index("--source") + 1] == "manual"
    assert argv[argv.index("--label") + 1] == "Obsidian Brain"
    assert argv[argv.index("--repo-size-bytes") + 1] == "123"
    assert argv[argv.index("--repo-compression") + 1] == "1.50"
    assert not [k for k in notice["env"] if k.startswith(("RESTIC_", "B2_"))]
    assert not any(PASSWORD in a for c in calls for a in c["argv"])
    assert not any(PASSWORD in a for a in argv)


def test_backup_partial_still_prunes_and_reports_partial(env):
    env.set_fake(rc={"backup": 3})
    assert vault_backup.main(["backup"]) == 0
    argv = env.notices()[0]["argv"]
    assert argv[argv.index("--outcome") + 1] == "partial"
    assert "--err-tail-file" in argv
    assert any("forget" in c["argv"] for c in env.calls())
    assert "exited 3" in env.log()


@pytest.mark.parametrize("rc_map,code,text", [
    ({"backup": 1}, 6, "restic backup exited 1"),
    ({"forget": 1}, 7, "restic forget exited 1"),
])
def test_backup_restic_failures(env, rc_map, code, text):
    env.set_fake(rc=rc_map)
    assert vault_backup.main(["backup"]) == code
    assert text in env.log()
    assert env.notices() == []  # the shell wrapper sends the fail notice


def test_backup_stats_failure_is_not_a_failure(env):
    env.set_fake(rc={"stats": 1})
    assert vault_backup.main(["backup"]) == 0
    argv = env.notices()[0]["argv"]
    assert "--no-repo-stats" in argv and "--repo-size-bytes" not in argv


@pytest.mark.parametrize("stats", [{"total_size": True}, {"total_size": -1}, {}])
def test_backup_bad_stats_values_drop_the_stats(env, stats):
    env.set_fake(stats=stats)
    assert vault_backup.main(["backup"]) == 0
    assert "--no-repo-stats" in env.notices()[0]["argv"]


def test_backup_snapshot_list_failure_keeps_prior_status(env):
    (env.home).mkdir(mode=0o700)
    (env.home / "backup-status.json").write_text(json.dumps({"lastSnapshotEpoch": 7, "lastRestoreDrill": {"ok": True}}))
    env.set_fake(rc={"snapshots": 1})
    assert vault_backup.main(["backup"]) == 0
    assert env.status == {"lastSnapshotEpoch": 7, "lastRestoreDrill": {"ok": True}}
    assert "prior value kept" in env.log()


def test_status_file_corrupt_is_replaced(env):
    env.home.mkdir(mode=0o700)
    (env.home / "backup-status.json").write_text("{not json")
    assert vault_backup.main(["backup"]) == 0
    assert "lastSnapshotEpoch" in env.status
    assert oct((env.home / "backup-status.json").stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("content,mode,text", [
    (None, 0o600, "unreadable"),
    ("export RESTIC_REPOSITORY=r\nexport RESTIC_PASSWORD=p\n", 0o644, "readable by others"),
    ("export RESTIC_REPOSITORY=r\nexport RESTIC_PASSWORD=p\nAWS_KEY=x\n", 0o600, "unknown key"),
    ("export RESTIC_REPOSITORY=r\nexport RESTIC_REPOSITORY=s\nexport RESTIC_PASSWORD=p\n", 0o600, "twice"),
    ("export RESTIC_REPOSITORY=r export RESTIC_PASSWORD=p\n", 0o600, "unquoted space"),
    ("export RESTIC_REPOSITORY=r\n", 0o600, "no RESTIC_PASSWORD"),
    ("RESTIC_REPOSITORY r\n", 0o600, "not KEY=VALUE"),
])
def test_env_file_refusals(env, content, mode, text):
    if content is None:
        env.envfile.unlink()
    else:
        env.envfile.write_text(content)
        env.envfile.chmod(mode)
    assert vault_backup.main(["backup"]) == 3
    assert text in env.log()
    assert env.calls() == []


def test_env_file_must_be_a_regular_file(env, tmp_path):
    env.envfile.unlink()
    env.envfile.mkdir()
    assert vault_backup.main(["backup"]) == 3
    assert "not a regular file" in env.log()


def test_env_file_comments_and_quotes(env):
    env.envfile.write_text('# note\n\nexport RESTIC_REPOSITORY="r"\nRESTIC_PASSWORD=\'a b\'\n')
    assert vault_backup.load_env_file(env.envfile) == {"RESTIC_REPOSITORY": "r", "RESTIC_PASSWORD": "a b"}


@pytest.mark.parametrize("config", ["{}", "[]", "not json", json.dumps({"vault_path": "/no/such/dir"})])
def test_config_refusals(env, config):
    env.config.write_text(config)
    assert vault_backup.main(["backup"]) == 3
    assert env.calls() == []


def test_no_live_db_exits_4_and_creates_nothing(env):
    env.db.unlink()
    assert vault_backup.main(["backup"]) == 4
    assert not env.db.exists()


def test_db_copy_missing_table_exits_5(env):
    conn = sqlite3.connect(env.db)
    conn.execute("DROP TABLE themes")
    conn.commit()
    conn.close()
    assert vault_backup.main(["backup"]) == 5
    assert "missing tables" in env.log()
    assert env.calls() == []


def test_db_copy_replaces_a_stale_temp_file(env):
    (env.home / "dump").mkdir(parents=True)
    (env.home / "dump" / "vault-index.db.tmp").write_text("stale")
    assert vault_backup.main(["backup"]) == 0


def test_check_db_rejects_an_empty_file(tmp_path):
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="no pages"):
        vault_backup.check_db(empty)


def test_restic_timeout_exits_124_and_kills_the_child(env, monkeypatch):
    monkeypatch.setenv("OBSIDIAN_BRAIN_BACKUP_RESTIC_LIMIT_S", "1")
    monkeypatch.setattr(vault_backup, "KILL_GRACE_S", 1)
    env.set_fake(sleep={"backup": 30})
    start = time.monotonic()
    assert vault_backup.main(["backup"]) == 124
    assert time.monotonic() - start < 15
    pid = env.calls()[0]["pid"]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert "restic backup timed out after 1s" in env.log()


def test_lock_busy_exits_75_and_leaves_the_running_log(env, monkeypatch):
    monkeypatch.setenv("OBSIDIAN_BRAIN_BACKUP_LOCK_WAIT_S", "1")
    env.home.mkdir(mode=0o700)
    (env.home / "backup.err.log").write_text("running job's line\n")
    with open(env.home / "backup.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert vault_backup.main(["backup"]) == 75
    assert env.log() == "running job's line\n"


@pytest.mark.parametrize("value", ["0", "01", "abc", "1234567"])
def test_bad_int_setting_exits_3(env, monkeypatch, value):
    monkeypatch.setenv("OBSIDIAN_BRAIN_BACKUP_RESTIC_LIMIT_S", value)
    assert vault_backup.main(["backup"]) == 3


def test_default_paths_refused_under_pytest(env, monkeypatch):
    monkeypatch.delenv("OBSIDIAN_BRAIN_RESTIC_NOTIFY")
    assert vault_backup.main(["backup"]) == 3
    assert env.calls() == []


def test_missing_notifier_is_logged_not_fatal(env):
    (env.bin / "notify.py").unlink()
    assert vault_backup.main(["backup"]) == 0
    assert "notifier" in env.log() and "missing" in env.log()


def test_lost_post_is_logged(env):
    (env.bin / "notify-log-line").write_text("2026-12-02 post failed: HTTP 500\n")
    assert vault_backup.main(["backup"]) == 0
    assert "was not delivered" in env.log()


def test_notifier_nonzero_exit_is_logged(env):
    (env.bin / "notify-rc").write_text("2")
    assert vault_backup.main(["backup"]) == 0
    assert "notifier exited 2" in env.log()


def test_scheduled_source_is_the_default(env, monkeypatch):
    monkeypatch.setenv("RESTIC_RUN_SOURCE", "restore-drill")
    assert vault_backup.main(["backup"]) == 0
    argv = env.notices()[0]["argv"]
    assert argv[argv.index("--source") + 1] == "scheduled"


def test_usage_and_unexpected_errors(env, monkeypatch):
    assert vault_backup.main([]) == 64
    assert vault_backup.main(["restore"]) == 64

    def boom(_root):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(vault_backup, "list_notes", boom)
    assert vault_backup.main(["backup"]) == 1
    assert "unexpected RuntimeError: kaboom" in env.log()


# --- time parsing and sampling ------------------------------------------------------------


@pytest.mark.parametrize("text,epoch", [
    ("2026-12-02T12:45:01.123456789Z", 1796215501),
    ("2026-12-02T05:45:01.1-07:00", 1796215501),
    ("2026-12-02T12:45:01+00:00", 1796215501),
])
def test_parse_restic_time(text, epoch):
    assert vault_backup.parse_restic_time(text) == epoch


def test_parse_restic_time_needs_an_offset():
    with pytest.raises(ValueError):
        vault_backup.parse_restic_time("2026-12-02T12:45:01")


def test_pick_samples_skips_new_notes_and_spreads_out(tmp_path):
    notes = []
    old = time.time() - 2 * 86400
    for i in range(20):
        p = tmp_path / f"n{i:02d}.md"
        p.write_text(str(i))
        if i < 15:
            os.utime(p, (old, old))
        notes.append(p.name)
    picked = [s["path"] for s in vault_backup.pick_samples(tmp_path, notes, time.time())]
    assert picked == ["n00.md", "n04.md", "n07.md", "n10.md", "n14.md"]


# --- drill ------------------------------------------------------------------------------


def test_drill_success_records_status_and_notifies(env):
    assert _backup_then_drill(env) == 0
    drill = env.status["lastRestoreDrill"]
    assert drill["ok"] is True
    assert drill["rows"] == {"access_log": 50, "themes": 5, "theme_members": 20}
    assert drill["md_count"] == 12
    assert "lastSnapshotEpoch" in env.status
    restore = [c["argv"] for c in env.calls() if "restore" in c["argv"]][0]
    assert restore[:2] == ["--no-lock", "restore"] and "--host" in restore
    assert "--retry-lock" not in restore
    argv = env.notices()[-1]["argv"]
    assert "--no-repo-stats" in argv
    assert argv[argv.index("--noun") + 1].startswith("Restore drill")
    target = Path(restore[restore.index("--target") + 1])
    assert not target.parent.exists()


def test_drill_allows_live_tables_that_shrank(env):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    conn = sqlite3.connect(env.db)
    conn.execute("DELETE FROM access_log WHERE id > 10")
    conn.commit()
    conn.close()
    assert vault_backup.main(["drill"]) == 0


@pytest.mark.parametrize("hours,code", [(47, 0), (49, 7)])
def test_drill_snapshot_age(env, hours, code):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours * 3600))
    env.set_fake(snap_time=stamp)
    assert vault_backup.main(["drill"]) == code


@pytest.mark.parametrize("fake", [{"rc": {"snapshots": 1}}, {"snapshots_out": "[]"},
                                  {"snapshots_out": "not json"}])
def test_drill_unreadable_snapshot_list_exits_7(env, fake):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    env.set_fake(**fake)
    assert vault_backup.main(["drill"]) == 7


def test_drill_restore_failure_exits_6(env):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    env.set_fake(rc={"restore": 1})
    assert vault_backup.main(["drill"]) == 6
    assert "restic restore exited 1" in env.log("restore-drill.err.log")


def _edit_case(env, edit) -> int:
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    dump = env.restored(env.home / "dump")
    edit = {k: [[f"{dump}/{a}", b] for a, b in v] if k == "sql" else
            ([f"{dump}/{x}" if not x.startswith("V/") else env.restored(env.vault) + x[1:] for x in v]
             if k == "delete" else {(env.restored(env.vault) + p[1:]): t for p, t in v.items()})
            for k, v in edit.items()}
    env.set_fake(restore_edit=edit)
    return vault_backup.main(["drill"])


@pytest.mark.parametrize("edit,code,text", [
    ({"delete": ["backup-meta.json"]}, 8, "missing or malformed"),
    ({"delete": ["vault-index.db"]}, 8, "missing from the snapshot"),
    ({"sql": [["vault-index.db", "DROP TABLE themes"]]}, 8, "missing tables"),
    ({"sql": [["vault-index.db", "DELETE FROM access_log"]]}, 9, "access_log has no rows"),
    ({"sql": [["vault-index.db", "DELETE FROM themes WHERE id > 2"]]}, 9, "the backup counted 5"),
    ({"delete": ["V/claude-sessions"]}, 10, "under 90% of live"),
    ({"write": {"V/claude-insights/note-00.md": "changed"}}, 10, "not byte-identical"),
])
def test_drill_detects_bad_restores(env, edit, code, text):
    assert _edit_case(env, edit) == code
    assert text in env.log("restore-drill.err.log")


def test_drill_zero_byte_db_exits_8(env):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    dump = env.restored(env.home / "dump")
    env.set_fake(restore_edit={"write": {f"{dump}/vault-index.db": ""}})
    assert vault_backup.main(["drill"]) == 8


def test_drill_meta_with_wrong_types_exits_8(env):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    dump = env.restored(env.home / "dump")
    env.set_fake(restore_edit={"write": {f"{dump}/backup-meta.json": json.dumps({"rows": [], "samples": []})}})
    assert vault_backup.main(["drill"]) == 8


def test_drill_consistent_truncation_is_caught_against_live(env):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    conn = sqlite3.connect(env.db)
    conn.executemany("INSERT INTO access_log (note_path) VALUES (?)", [("x",)] * 100)
    conn.commit()
    conn.close()
    assert vault_backup.main(["drill"]) == 9
    assert "under 90% of live 150" in env.log("restore-drill.err.log")


def test_drill_with_no_samples_fails(env):
    for note in env.vault.rglob("*.md"):
        os.utime(note, None)
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    snapshot_epoch = env.status["lastSnapshotEpoch"]
    vault_backup.update_status(env.home, "lastRestoreDrill", {"epoch": 1, "ok": True})
    started = int(time.time())
    assert vault_backup.main(["drill"]) == 10
    assert "no sample notes" in env.log("restore-drill.err.log")
    assert env.status["lastSnapshotEpoch"] == snapshot_epoch
    drill = env.status["lastRestoreDrill"]
    assert drill["ok"] is False
    assert drill["exit"] == 10
    assert drill["reason"] == "the backup recorded no sample notes to compare"
    assert started <= drill["epoch"] <= int(time.time())


def test_lock_busy_drill_leaves_status_unchanged(env, monkeypatch):
    monkeypatch.setenv("OBSIDIAN_BRAIN_BACKUP_LOCK_WAIT_S", "1")
    assert _backup_then_drill(env) == 0
    status = env.home / "backup-status.json"
    before = status.read_bytes()
    with open(env.home / "backup.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert vault_backup.main(["drill"]) == 75
    assert status.read_bytes() == before


def test_drill_cleanup_failure_exits_11(env, monkeypatch):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0
    monkeypatch.setattr(vault_backup.shutil, "rmtree", lambda *a, **k: None)
    assert vault_backup.main(["drill"]) == 11
    assert "was not removed" in env.log("restore-drill.err.log")
    assert [p.name[:9] for p in (env.tmp / "tmp").iterdir()] == ["ob-drill-"]
    drill = env.status["lastRestoreDrill"]
    assert drill["ok"] is False
    assert drill["exit"] == 11
    assert "was not removed" in drill["reason"]


@pytest.mark.parametrize("write_fails", [False, True])
@pytest.mark.parametrize("error,code,reason", [
    (vault_backup.JobError(10, "long reason " * 30), 10, ("long reason " * 30)[:300]),
    (SystemExit(143), 143, "SystemExit: 143"),
    (RuntimeError("boom"), vault_backup.EXIT_FAILED, "RuntimeError: boom"),
])
def test_drill_reraises_the_original_failure(env, monkeypatch, error, code, reason, write_fails):
    writes = []

    def fail_checks(_job, _scratch):
        raise error

    def fail_write(_home, key, _value):
        writes.append(key)
        raise OSError("status write failed")

    monkeypatch.setattr(vault_backup, "_drill_checks", fail_checks)
    if write_fails:
        monkeypatch.setattr(vault_backup, "update_status", fail_write)
    with pytest.raises(type(error)) as caught:
        vault_backup.run_drill()
    assert caught.value is error
    assert not list((env.tmp / "tmp").iterdir())
    if write_fails:
        assert writes == ["lastRestoreDrill"]
    else:
        drill = env.status["lastRestoreDrill"]
        assert drill["ok"] is False
        assert drill["exit"] == code
        assert drill["reason"] == reason


def test_drill_live_db_unreadable_exits_4(env, monkeypatch):
    env.set_fake(snap_time=_now_restic())
    assert vault_backup.main(["backup"]) == 0

    def broken(_path):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(vault_backup.vault_index, "_connect", broken)
    assert vault_backup.main(["drill"]) == 4


# --- signals (real subprocess) ------------------------------------------------------------


def test_sigterm_kills_restic_and_exits_143(env):
    env.set_fake(sleep={"backup": 60})
    child_env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    proc = subprocess.Popen([sys.executable, str(REPO / "hooks" / "vault_backup.py"), "backup"],
                            env=child_env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 20
    while not env.calls() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert env.calls(), "fake restic never started"
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) == 143
    with pytest.raises(ProcessLookupError):
        os.kill(env.calls()[0]["pid"], 0)
    assert "stopped by a signal" in env.log()
