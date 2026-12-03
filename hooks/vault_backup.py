"""Restic backup of the vault notes, index DB and config, and its restore drill (#356).

    python3 hooks/vault_backup.py backup
    python3 hooks/vault_backup.py drill

Run by ops/backup-obsidian-brain.sh and ops/restore-drill-obsidian-brain.sh under launchd.
Those wrappers send the failure alert (trap EXIT), so this module never sends a fail
notice; it sends only the success (or partial) notice, because it holds the repo stats.

Credentials: the env file (RESTIC_REPOSITORY, RESTIC_PASSWORD, B2_ACCOUNT_ID,
B2_ACCOUNT_KEY) is parsed here and passed only in restic's own environment. The notifier
runs with none of them and gets the repo size as an argument.

Stdlib only; Python 3.9-safe (launchd runs /usr/bin/python3). Exit codes are in EXIT_*
below and in docs/plans/356-restic-backup-plan.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import vault_index

EXIT_OK = 0
EXIT_FAILED = 1  # an unexpected error; the log has its type and message
EXIT_SETUP = 3
EXIT_NO_DB = 4
EXIT_DUMP = 5
EXIT_RESTIC = 6  # backup: restic backup failed; drill: restic restore failed
EXIT_FORGET_OR_STALE = 7  # backup: restic forget failed; drill: snapshot stale/unreadable
EXIT_RESTORED_DB = 8
EXIT_ROWS = 9
EXIT_NOTES = 10
EXIT_CLEANUP = 11
EXIT_LOCKED = 75
EXIT_TIMEOUT = 124
EXIT_SIGNAL = 143

HOST = "obsidian-brain"
LABEL = "Obsidian Brain"
FOOTER = "~/.claude/obsidian-brain"
DB_NAME = "vault-index.db"
META_NAME = "backup-meta.json"
ALL_TABLES = ("notes", "access_log", "themes", "theme_members")
# Rows a reindex cannot rebuild: the drill's data guards run on these only.
KEPT_TABLES = ("access_log", "themes", "theme_members")
LIVE_TOLERANCE = 0.9
SAMPLE_COUNT = 5
SAMPLE_MIN_AGE_S = 86400
RETENTION = ("--keep-daily", "7", "--keep-weekly", "4", "--keep-monthly", "6")
ENV_ALLOWED = ("RESTIC_REPOSITORY", "RESTIC_PASSWORD", "B2_ACCOUNT_ID", "B2_ACCOUNT_KEY")
ENV_REQUIRED = ("RESTIC_REPOSITORY", "RESTIC_PASSWORD")
PASSTHROUGH = ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "TZ")
LOST_POST = ("post failed", "post HTTPError", "no webhook configured", "notify main failed")
KILL_GRACE_S = 5

# Overrides; tests must set every one of them (see _paths).
ENV_HOME = "OBSIDIAN_BRAIN_BACKUP_HOME"
ENV_ENVFILE = "OBSIDIAN_BRAIN_BACKUP_ENV"
ENV_NOTIFY = "OBSIDIAN_BRAIN_RESTIC_NOTIFY"
ENV_NOTIFY_LOG = "OBSIDIAN_BRAIN_RESTIC_NOTIFY_LOG"
ENV_CONFIG = "OBSIDIAN_BRAIN_CONFIG"

_CHILD: "subprocess.Popen | None" = None


class JobError(Exception):
    """A failure with its exit code; the message goes to the job's error log."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# --- paths, logging, settings ------------------------------------------------------


def _paths() -> dict:
    """Resolve every outside path. Under pytest each one must be overridden, so a test
    can never post to the real webhook or read the real env file."""
    home = Path.home()
    names = {
        "home": (ENV_HOME, home / ".claude" / "obsidian-brain" / "backup"),
        "envfile": (ENV_ENVFILE, home / ".config" / "restic" / "obsidian-brain.env"),
        "notify": (ENV_NOTIFY, home / ".config" / "restic" / "restic-notify.py"),
        "notify_log": (ENV_NOTIFY_LOG, home / ".config" / "restic" / "notify.err.log"),
        "config": (ENV_CONFIG, home / ".claude" / "obsidian-brain-config.json"),
    }
    out = {}
    for key, (var, default) in names.items():
        value = os.environ.get(var)
        if not value and "PYTEST_CURRENT_TEST" in os.environ:
            raise JobError(EXIT_SETUP, f"refusing the default {key} path under pytest; set {var}")
        out[key] = Path(value) if value else default
    return out


def _int_setting(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    if re.fullmatch(r"[1-9][0-9]{0,5}", raw):
        return int(raw)
    raise JobError(EXIT_SETUP, f"{name}={raw!r} is not a whole number from 1 to 999999")


class Log:
    def __init__(self, path: Path):
        self.path = path

    def reset(self) -> None:
        fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)

    def write(self, message: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(f"{stamp} {message}\n")
        except OSError:
            print(message, file=sys.stderr)


# --- env file and config -------------------------------------------------------------


def load_env_file(path: Path) -> dict:
    """Parse the restic env file. Refuse anything but an owner-only regular file of
    `[export ]KEY=VALUE` lines with known keys, each set once."""
    try:
        st = os.stat(path)
    except OSError as exc:
        raise JobError(EXIT_SETUP, f"env file {path} unreadable: {exc.strerror}") from None
    if not stat.S_ISREG(st.st_mode):
        raise JobError(EXIT_SETUP, f"env file {path} is not a regular file")
    if st.st_mode & 0o077:
        raise JobError(EXIT_SETUP, f"env file {path} is readable by others (mode {oct(st.st_mode & 0o777)}); chmod 600")
    if st.st_uid != os.geteuid():
        raise JobError(EXIT_SETUP, f"env file {path} is not owned by this user")
    values: dict = {}
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.fullmatch(r"(?:export\s+)?([A-Z0-9_]+)=(.*)", line)
            if not m:
                raise JobError(EXIT_SETUP, f"env file {path} line {lineno} is not KEY=VALUE")
            key, value = m.group(1), m.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            elif re.search(r"\s", value):
                raise JobError(EXIT_SETUP, f"env file {path} line {lineno} has an unquoted space")
            if key not in ENV_ALLOWED:
                raise JobError(EXIT_SETUP, f"env file {path} line {lineno} sets unknown key {key}")
            if key in values:
                raise JobError(EXIT_SETUP, f"env file {path} sets {key} twice")
            values[key] = value
    for key in ENV_REQUIRED:
        if not values.get(key):
            raise JobError(EXIT_SETUP, f"env file {path} has no {key}")
    return values


def load_vault_path(config: Path) -> Path:
    try:
        with open(config, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise JobError(EXIT_SETUP, f"config {config} unreadable: {exc}") from None
    vault = data.get("vault_path") if isinstance(data, dict) else None
    if not isinstance(vault, str) or not vault:
        raise JobError(EXIT_SETUP, f"config {config} has no vault_path")
    path = Path(os.path.expanduser(vault))
    if not path.is_dir():
        raise JobError(EXIT_SETUP, f"vault {path} is not a directory")
    return path


# --- subprocesses --------------------------------------------------------------------


def _base_env() -> dict:
    return {k: os.environ[k] for k in PASSTHROUGH if k in os.environ}


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=KILL_GRACE_S)
            return
        except subprocess.TimeoutExpired:
            continue


def _on_signal(signum, _frame):
    child = _CHILD
    if child is not None and child.poll() is None:
        _kill_group(child)
    raise SystemExit(EXIT_SIGNAL)


class Restic:
    def __init__(self, creds: dict, log: Log, limit_s: int):
        binary = shutil.which("restic")
        if not binary:
            raise JobError(EXIT_SETUP, "no restic on PATH")
        self.binary = binary
        self.env = {**_base_env(), **creds}
        self.log = log
        self.limit_s = limit_s

    def run(self, args: list, stdout_path: "Path | None" = None) -> int:
        """Run restic with a time limit, in its own process group. Return its exit code;
        raise JobError(124) at the limit."""
        global _CHILD
        rest = list(args)
        while rest and rest[0].startswith("--"):
            rest = rest[2:] if rest[0] == "--retry-lock" else rest[1:]
        name = rest[0] if rest else "?"
        out = open(stdout_path, "w", encoding="utf-8") if stdout_path else subprocess.DEVNULL
        err = open(self.log.path, "a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                [self.binary, *args], env=self.env, stdin=subprocess.DEVNULL,
                stdout=out, stderr=err, start_new_session=True,
            )
            _CHILD = proc
            try:
                return proc.wait(timeout=self.limit_s)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                raise JobError(EXIT_TIMEOUT, f"restic {name} timed out after {self.limit_s}s") from None
            finally:
                _CHILD = None
        finally:
            err.close()
            if stdout_path:
                out.close()


def notify(paths: dict, log: Log, outcome: str, started: float, extra: list) -> None:
    """Send the success or partial notice. Never fatal: a problem is logged."""
    notifier = paths["notify"]
    if not notifier.is_file():
        log.write(f"notifier {notifier} missing; no {outcome} notice sent")
        return
    source = "manual" if os.environ.get("RESTIC_RUN_SOURCE") == "manual" else "scheduled"
    argv = [
        sys.executable, str(notifier), "--outcome", outcome, "--rc", "0",
        "--duration-s", str(int(time.time() - started)), "--source", source,
        "--label", LABEL, "--footer-path", FOOTER, *extra,
    ]
    notify_log = paths["notify_log"]
    before = notify_log.stat().st_size if notify_log.is_file() else 0
    try:
        done = subprocess.run(argv, env=_base_env(), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.write(f"notifier did not run: {exc}")
        return
    if done.returncode != 0:
        log.write(f"notifier exited {done.returncode}: {done.stderr.strip()[-500:]}")
        return
    try:
        with open(notify_log, encoding="utf-8", errors="replace") as fh:
            fh.seek(before)
            added = fh.read()
    except OSError:
        added = ""
    if any(marker in added for marker in LOST_POST):
        log.write(f"the {outcome} notice was not delivered (see {notify_log})")


# --- status file, timestamps, locks --------------------------------------------------


def _write_json(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update_status(home: Path, key: str, value) -> None:
    """Read-merge-write, so the backup and the drill keep each other's keys."""
    path = home / "backup-status.json"
    data: dict = {}
    try:
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    data[key] = value
    _write_json(path, data)


def parse_restic_time(text: str) -> float:
    """Epoch seconds from restic's RFC3339Nano time. Python 3.9's fromisoformat reads
    neither `Z` nor 1-9 fraction digits, so drop the fraction and spell out UTC."""
    text = re.sub(r"\.\d+", "", text.strip())
    text = re.sub(r"Z$", "+00:00", text)
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None:
        raise ValueError(f"restic time {text!r} has no offset")
    return stamp.timestamp()


def latest_snapshot_epoch(path: Path) -> float:
    with open(path, encoding="utf-8") as fh:
        snaps = json.load(fh)
    if not isinstance(snaps, list) or not snaps:
        raise ValueError("no snapshots")
    return max(parse_restic_time(s["time"]) for s in snaps)


def take_lock(home: Path, wait_s: int):
    import fcntl

    fh = open(home / "backup.lock", "a")
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            if time.monotonic() >= deadline:
                fh.close()
                raise JobError(EXIT_LOCKED, f"backup.lock still held after {wait_s}s") from None
            time.sleep(1)


# --- DB and notes --------------------------------------------------------------------


def check_db(path: Path) -> dict:
    """Rows per table of a DB copy that passes integrity_check, has pages and has every
    table. A 0-byte file says `ok` to integrity_check, hence the page count."""
    conn = vault_index.connect_read_only(str(path))
    try:
        result = conn.execute("PRAGMA integrity_check").fetchall()
        if [tuple(r) for r in result] != [("ok",)]:
            raise ValueError(f"integrity_check: {result[:3]}")
        if conn.execute("PRAGMA page_count").fetchone()[0] <= 0:
            raise ValueError("no pages")
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [t for t in ALL_TABLES if t not in names]
        if missing:
            raise ValueError(f"missing tables {missing}")
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ALL_TABLES}
    finally:
        conn.close()


def snapshot_db(live: Path, dump_dir: Path) -> dict:
    """VACUUM INTO a consistent copy, check it, then move it into place."""
    final, tmp = dump_dir / DB_NAME, dump_dir / (DB_NAME + ".tmp")
    for p in (final, tmp):
        if p.exists():
            p.unlink()
    try:
        conn = vault_index._connect(str(live))
        try:
            conn.execute("VACUUM INTO ?", (str(tmp),))
        finally:
            conn.close()
        rows = check_db(tmp)
    except (sqlite3.Error, ValueError) as exc:
        raise JobError(EXIT_DUMP, f"DB copy failed: {type(exc).__name__}: {exc}") from None
    os.chmod(tmp, 0o600)
    os.replace(tmp, final)
    return rows


def live_rows(live: Path) -> dict:
    try:
        conn = vault_index._connect(str(live))
        try:
            return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in KEPT_TABLES}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise JobError(EXIT_NO_DB, f"live DB unreadable: {exc}") from None


def list_notes(root: Path) -> list:
    """Relative paths of the `.md` notes under root, skipping dot folders (.obsidian,
    .trash) and in-flight `.tmp` files, in sorted order."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in filenames:
            if name.endswith(".md") and not name.startswith("."):
                found.append(os.path.relpath(os.path.join(dirpath, name), root))
    return sorted(found)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pick_samples(vault: Path, notes: list, now: float) -> list:
    """Up to SAMPLE_COUNT notes older than a day, spread through the sorted list."""
    old = []
    for rel in notes:
        try:
            if os.stat(vault / rel).st_mtime < now - SAMPLE_MIN_AGE_S:
                old.append(rel)
        except OSError:
            continue
    if len(old) <= SAMPLE_COUNT:
        chosen = old
    else:
        step = (len(old) - 1) / (SAMPLE_COUNT - 1)
        chosen = [old[round(i * step)] for i in range(SAMPLE_COUNT)]
    return [{"path": rel, "sha256": _sha256(vault / rel)} for rel in chosen]


def _under(scratch: Path, live_path: Path) -> Path:
    """Where restic restored live_path: it keeps the absolute path below the target."""
    return scratch / os.path.abspath(str(live_path)).lstrip("/")


# --- the two jobs --------------------------------------------------------------------


class Job:
    def __init__(self, log_name: str):
        self.started = time.time()
        self.paths = _paths()
        self.home = self.paths["home"]
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.home, 0o700)
        self.log = Log(self.home / log_name)
        self.lock = take_lock(self.home, _int_setting("OBSIDIAN_BRAIN_BACKUP_LOCK_WAIT_S", 3600))
        self.log.reset()
        self.creds = load_env_file(self.paths["envfile"])
        self.vault = load_vault_path(self.paths["config"])
        self.db = Path(vault_index._default_db_path())
        if not self.db.is_file():
            raise JobError(EXIT_NO_DB, f"no live DB at {self.db}")
        limit = _int_setting("OBSIDIAN_BRAIN_BACKUP_RESTIC_LIMIT_S", 3600)
        self.restic = Restic(self.creds, self.log, limit)
        self.dump_dir = self.home / "dump"


def run_backup() -> int:
    job = Job("backup.err.log")
    job.dump_dir.mkdir(mode=0o700, exist_ok=True)
    rows = snapshot_db(job.db, job.dump_dir)
    notes = list_notes(job.vault)
    meta = {
        "taken_at": int(time.time()),
        "rows": rows,
        "md_count": len(notes),
        "samples": pick_samples(job.vault, notes, time.time()),
    }
    _write_json(job.dump_dir / META_NAME, meta)

    summary = job.home / ".last-backup-summary.json"
    rc = job.restic.run([
        "--retry-lock", "10m", "backup", "--host", HOST, "--tag", HOST, "--json",
        "--exclude-caches", "--exclude", ".DS_Store", "--exclude", "*.tmp",
        "--exclude", str(job.vault / ".obsidian" / "workspace*.json"),
        str(job.dump_dir), str(job.vault), str(job.paths["config"]),
    ], stdout_path=summary)
    if rc not in (0, 3):
        raise JobError(EXIT_RESTIC, f"restic backup exited {rc}")
    outcome = "partial" if rc == 3 else "success"
    if rc == 3:
        job.log.write("restic backup exited 3: some files could not be read; the snapshot was saved")

    rc = job.restic.run(["--retry-lock", "10m", "forget", "--host", HOST, *RETENTION, "--prune"])
    if rc != 0:
        raise JobError(EXIT_FORGET_OR_STALE, f"restic forget exited {rc}")

    snaps = job.home / ".snapshots.json"
    rc = job.restic.run(["--no-lock", "snapshots", "--host", HOST, "--json"], stdout_path=snaps)
    try:
        if rc != 0:
            raise ValueError(f"restic snapshots exited {rc}")
        update_status(job.home, "lastSnapshotEpoch", int(latest_snapshot_epoch(snaps)))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        job.log.write(f"lastSnapshotEpoch not updated (prior value kept): {exc}")

    extra = ["--summary-json", str(summary)]
    stats = job.home / ".stats.json"
    try:
        rc = job.restic.run(["--no-lock", "stats", "--mode", "raw-data", "--json"], stdout_path=stats)
        if rc != 0:
            raise ValueError(f"restic stats exited {rc}")
        with open(stats, encoding="utf-8") as fh:
            data = json.load(fh)
        size = data.get("total_size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError("no total_size")
        extra += ["--repo-size-bytes", str(size)]
        ratio = data.get("compression_ratio")
        if isinstance(ratio, (int, float)) and not isinstance(ratio, bool):
            extra += ["--repo-compression", f"{ratio:.2f}"]
    except (JobError, OSError, ValueError) as exc:
        job.log.write(f"no repo stats in the notice: {exc}")
        extra.append("--no-repo-stats")
    if outcome == "partial":
        extra += ["--err-tail-file", str(job.log.path)]
    notify(job.paths, job.log, outcome, job.started, extra)
    print(f"obsidian-brain backup: {outcome}")
    return EXIT_OK


def _drill_checks(job: Job, scratch: Path) -> dict:
    max_age_h = _int_setting("OBSIDIAN_BRAIN_BACKUP_MAX_AGE_HOURS", 48)
    snaps = scratch / ".snapshots.json"
    rc = job.restic.run(["--no-lock", "snapshots", "--host", HOST, "--latest", "1", "--json"],
                        stdout_path=snaps)
    try:
        if rc != 0:
            raise ValueError(f"restic snapshots exited {rc}")
        age = time.time() - latest_snapshot_epoch(snaps)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise JobError(EXIT_FORGET_OR_STALE, f"cannot read the latest snapshot time: {exc}") from None
    if age > max_age_h * 3600:
        raise JobError(EXIT_FORGET_OR_STALE, f"latest snapshot is {age / 3600:.1f}h old (limit {max_age_h}h)")

    target = scratch / "restore"
    target.mkdir(mode=0o700)
    rc = job.restic.run(["--no-lock", "restore", "latest", "--host", HOST, "--target", str(target)])
    if rc != 0:
        raise JobError(EXIT_RESTIC, f"restic restore exited {rc}")

    dump = _under(target, job.dump_dir)
    try:
        with open(dump / META_NAME, encoding="utf-8") as fh:
            meta = json.load(fh)
        meta_rows = meta["rows"]
        samples = meta["samples"]
        if not isinstance(meta_rows, dict) or not isinstance(samples, list):
            raise TypeError("rows or samples has the wrong type")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise JobError(EXIT_RESTORED_DB, f"{META_NAME} missing or malformed in the snapshot: {exc}") from None
    restored_db = dump / DB_NAME
    if not restored_db.is_file():
        raise JobError(EXIT_RESTORED_DB, f"{DB_NAME} missing from the snapshot")
    try:
        rows = check_db(restored_db)
    except (sqlite3.Error, ValueError) as exc:
        raise JobError(EXIT_RESTORED_DB, f"restored DB failed its checks: {exc}") from None

    live = live_rows(job.db)
    for table in KEPT_TABLES:
        got, want, now = rows[table], meta_rows.get(table), live[table]
        if got == 0:
            raise JobError(EXIT_ROWS, f"restored {table} has no rows")
        if got != want:
            raise JobError(EXIT_ROWS, f"restored {table} has {got} rows; the backup counted {want}")
        if got < LIVE_TOLERANCE * now:
            raise JobError(EXIT_ROWS, f"restored {table} has {got} rows, under 90% of live {now}")

    vault = _under(target, job.vault)
    restored_notes = len(list_notes(vault)) if vault.is_dir() else 0
    live_notes = len(list_notes(job.vault))
    if restored_notes < LIVE_TOLERANCE * live_notes:
        raise JobError(EXIT_NOTES, f"restored {restored_notes} notes, under 90% of live {live_notes}")
    if not samples:
        raise JobError(EXIT_NOTES, "the backup recorded no sample notes to compare")
    for sample in samples:
        path = vault / sample["path"]
        try:
            same = _sha256(path) == sample["sha256"]
        except OSError:
            same = False
        if not same:
            raise JobError(EXIT_NOTES, f"restored note {sample['path']} missing or not byte-identical")
    return {"rows": {t: rows[t] for t in KEPT_TABLES}, "md_count": restored_notes,
            "snapshot_age_h": round(age / 3600, 1)}


def run_drill() -> int:
    job = Job("restore-drill.err.log")
    try:
        scratch = Path(tempfile.mkdtemp(prefix="ob-drill-"))
        try:
            result = _drill_checks(job, scratch)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        if scratch.exists():
            raise JobError(EXIT_CLEANUP, f"the drill passed but {scratch} (a restored copy) was not removed")
        update_status(job.home, "lastRestoreDrill", {"epoch": int(time.time()), "ok": True, **result})
        notify(job.paths, job.log, "success", job.started,
               ["--noun", f"Restore drill (snapshot {result['snapshot_age_h']} h old)", "--no-repo-stats"])
        print(f"obsidian-brain restore drill: ok ({result})")
    except Exception as exc:  # JobError, or an unexpected error that main() maps to EXIT_FAILED
        _record_failed_drill(job, exc.code if isinstance(exc, JobError) else EXIT_FAILED, exc)
        raise
    except SystemExit as exc:  # timeout (124) or signal (143)
        _record_failed_drill(job, exc.code, exc)
        raise
    return EXIT_OK


def _record_failed_drill(job: Job, code, exc: BaseException) -> None:
    """Mark the drill as failed in the status file so vault-doctor reports it; never mask exc."""
    try:
        update_status(job.home, "lastRestoreDrill", {
            "epoch": int(time.time()), "ok": False, "exit": code,
            "reason": (str(exc) if isinstance(exc, JobError) else f"{type(exc).__name__}: {exc}")[:300],
        })
    except OSError:
        pass


def main(argv: "list | None" = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    jobs = {"backup": (run_backup, "backup.err.log"), "drill": (run_drill, "restore-drill.err.log")}
    if len(args) != 1 or args[0] not in jobs:
        print("usage: vault_backup.py backup|drill", file=sys.stderr)
        return 64
    run, log_name = jobs[args[0]]
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, _on_signal)
    try:
        return run()
    except JobError as exc:
        # A run that finds the lock busy must not write into the running job's log.
        _log_failure(log_name, str(exc), to_file=exc.code != EXIT_LOCKED)
        return exc.code
    except SystemExit as exc:
        if exc.code == EXIT_SIGNAL:
            _log_failure(log_name, "stopped by a signal; the running restic call was killed")
        raise
    except Exception as exc:  # the wrapper still alerts; keep the cause in the log
        _log_failure(log_name, f"unexpected {type(exc).__name__}: {exc}")
        return EXIT_FAILED


def _log_failure(log_name: str, message: str, to_file: bool = True) -> None:
    print(f"obsidian-brain {log_name.split('.')[0]}: {message}", file=sys.stderr)
    if not to_file:
        return
    try:
        home = _paths()["home"]
        if home.is_dir():
            Log(home / log_name).write(message)
    except JobError:
        pass


if __name__ == "__main__":
    sys.exit(main())
