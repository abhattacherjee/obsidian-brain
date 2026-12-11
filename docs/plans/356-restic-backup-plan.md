# #356 Restic backup of the vault DB and notes, with a restore drill: plan

Issue: #356. Base: `develop`. Branch: `feature/356-restic-backup`.

## Goal

Back up the vault notes, the index DB and the config to a separate B2 restic repo every day.
Prove once a week that the latest snapshot restores. Alert Discord on success and failure.
Make a dead job visible in `/vault-doctor`.

## Live facts (measured 2026-12-02, not copied from the issue)

| Fact | Value |
|---|---|
| Vault | `~/obsidian/claude-code-vault`, 183 MB, 30,114 `.md` files |
| Index DB | `~/.claude/obsidian-brain-vault.db`, WAL mode, `VACUUM INTO` copy 258 MB in 2.9 s, comes out in `delete` journal mode |
| Non-derivable rows | `access_log` 24,943 (grows 40-903 a day over the last 10 days), `themes` 346, `theme_members` 2,885 |
| restic | 0.19.1 at `/opt/homebrew/bin/restic` |
| launchd python | `/usr/bin/python3` is 3.9.6; there is no `/opt/homebrew/bin/python3` |
| Repo | `b2:<bucket>:obsidian-brain`, created 2026-12-02 with `restic init`; env file `~/.config/restic/obsidian-brain.env` (0600, B2 key reused from `wealth.env`, new repo password) |
| Busy slots | openclaw 00:30/12:30, wealth 03:30/15:30, wealth drill Sun 04:30, photography 07:00, photography drill Sun 07:30, openclaw verify day 1 10:00 |
| Notifier | `~/.config/restic/restic-notify.py`; `--source` takes only `scheduled`/`manual`; without `--repo-size-bytes` or `--no-repo-stats` it runs `restic stats` on the OpenClaw repo |

## Design

- **Python core, thin shell.** `hooks/vault_backup.py` (stdlib, Python 3.9-safe, `from __future__ import annotations`) holds all logic, so the 90% coverage gate (`source = hooks`) applies. `ops/backup-obsidian-brain.sh` and `ops/restore-drill-obsidian-brain.sh` run it and own the failure alert through `trap finish EXIT`. Python never sends a fail notice; it sends only the success notice (it has the repo stats). So a Python crash, a missing interpreter or an early exit still alerts, once.
- **Credentials reach restic only.** Neither shell script sources the env file. Python parses it, refuses it unless it is a regular file with no group/other bits, and passes `RESTIC_REPOSITORY`, `RESTIC_PASSWORD`, `B2_ACCOUNT_ID`, `B2_ACCOUNT_KEY` only in the `env=` of restic's own subprocess. The notifier runs with an environment that has none of them, and gets `--repo-size-bytes` from Python's own `restic stats`.
- **DB copy.** `vault_index._connect(live)` then `VACUUM INTO ?` (bound parameter) into `<backup home>/dump/vault-index.db.tmp`, then checks on the copy (`vault_index.connect_read_only`): `PRAGMA integrity_check` exactly `ok`, `page_count > 0`, tables `notes`, `access_log`, `themes`, `theme_members` present. Then rename to `vault-index.db`. No raw `sqlite3.connect`, so CI #192 needs no allowlist change.
- **Sidecar** `<backup home>/dump/backup-meta.json`: `{"taken_at": epoch, "rows": {table: n}, "md_count": n, "samples": [{"path": rel, "sha256": hex}]}`. Samples: up to 5 notes, evenly spaced through the sorted list of `.md` files whose mtime is older than 24 h. Hashes are compared with restored bytes, never with live files (`/recall` rewrites live notes).
- **Restic calls.** All take `--host obsidian-brain`. Each runs under a time limit (`subprocess.Popen(start_new_session=True)`, at the limit SIGTERM the group, SIGKILL after 5 s, exit 124). Read-only calls (`snapshots`, `stats`) add `--no-lock`, so a killed read cannot leave a lock that blocks `forget --prune`. `backup` and `forget` add `--retry-lock 10m`.
- **One lock.** `fcntl.flock` on `<backup home>/backup.lock`, shared by both jobs, waiting up to 3600 s (both fire together after a Mac wakes). Busy after the wait: exit 75.
- **Status file** `<backup home>/backup-status.json`, read-merge-write, temp file + rename, 0600: `lastSnapshotEpoch` (backup) and `lastRestoreDrill` `{epoch, ok, rows, md_count}` (drill; a failed drill writes `{epoch, ok: false, exit, reason}`).
- **Paths.** `<backup home>` = `$OBSIDIAN_BRAIN_BACKUP_HOME` or `~/.claude/obsidian-brain/backup` (0700). Env file: `$OBSIDIAN_BRAIN_BACKUP_ENV` or `~/.config/restic/obsidian-brain.env`. Notifier: `$OBSIDIAN_BRAIN_RESTIC_NOTIFY` or `~/.config/restic/restic-notify.py`. DB: `vault_index._default_db_path()`. Config: `$OBSIDIAN_BRAIN_CONFIG` or `~/.claude/obsidian-brain-config.json`; `vault_path` is required.
- **Slots.** Backup daily 05:45. Drill Sunday 06:15 (it waits on the lock if the backup is still running).

## Interfaces

`hooks/vault_backup.py`:

```text
python3 hooks/vault_backup.py backup     # exit 0 ok
python3 hooks/vault_backup.py drill      # exit 0 ok
```

| Exit | backup | drill |
|---|---|---|
| 0 | done | passed |
| 3 | env file or config refused (missing, bad mode, missing key, no `vault_path`) | same |
| 4 | no live DB | no live DB |
| 5 | DB copy failed (SQLite error, integrity not `ok`, zero pages, table missing) | - |
| 6 | `restic backup` failed (restic exit 3, partial, counts as failed) | `restic restore` failed |
| 7 | `restic forget` failed | latest snapshot unreadable or older than `OBSIDIAN_BRAIN_BACKUP_MAX_AGE_HOURS` (default 48) |
| 8 | - | restored DB fails integrity, zero pages or a missing table; or `backup-meta.json` missing or malformed |
| 9 | - | a non-derivable table is 0, differs from `backup-meta.json`, or is below 90% of live |
| 10 | - | restored `.md` count below 90% of live, zero samples, or a sample hash differs |
| 11 | - | the drill passed but its scratch dir could not be removed |
| 75 | lock busy after the wait | same |
| 124 | a restic call hit its limit (`OBSIDIAN_BRAIN_BACKUP_RESTIC_LIMIT_S`, default 3600) | same |
| 143 | SIGTERM | same |

Every non-zero exit writes one line naming the cause to the job's error log: `<backup home>/backup.err.log` or `restore-drill.err.log`. `restic stats` failing or timing out is not a failure: the success notice then passes `--no-repo-stats`.

Backup set: `<backup home>/dump`, the vault, the config file. Excludes: `.DS_Store`, `<vault>/.obsidian/workspace*.json`, `--exclude-caches`. Retention: `forget --host obsidian-brain --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune`.

Drill: restore `latest --host obsidian-brain` into `tempfile.mkdtemp()` (0700), find the restored DB, meta and vault under `<scratch>/<absolute live path>`, run the checks in the exit table order, record `lastRestoreDrill`, remove scratch in `finally`.

Notifier argv (success, from Python): `--outcome success --rc 0 --duration-s N --source <scheduled|manual> --label "Obsidian Brain" --footer-path "~/.claude/obsidian-brain" [--noun "Restore drill"] (--repo-size-bytes N [--repo-compression R] | --no-repo-stats) [--summary-json <backup summary>]`. `--source` comes from `RESTIC_RUN_SOURCE`; anything but `manual` is `scheduled`. A lost post (the notifier's own log gains `post failed`, `post HTTPError`, `no webhook configured` or `notify main failed`) is written to the error log; the exit code stays 0.

## Tasks

### Task 1: `hooks/vault_backup.py` backup path + tests

Delegate: claude — credential isolation and the subprocess/timeout/lock design are the security-relevant core; I write it and review it myself.

Files: `hooks/vault_backup.py`, `tests/test_vault_backup.py`.
Tests use a fake `restic` (a Python script on a temp `PATH` that logs argv and env keys, and serves `backup`/`snapshots`/`stats`/`forget`/`restore` from a temp dir) and a stub notifier that logs argv and env keys. No test runs real restic, B2 or Discord.

### Task 2: drill path + tests

Delegate: claude — same module and fakes as Task 1; splitting it across writers would put two writers on one file.

### Task 3: ops scripts, launchd plists, installer, README

Delegate: claude — needs a live run under the plist environment and the real notifier, which cx cannot do.

Files: `ops/backup-obsidian-brain.sh`, `ops/restore-drill-obsidian-brain.sh`, `ops/install-backup-launchd.sh` (`[--only <label>]`: render `__REPO__`/`__HOME__`, `launchctl bootout` then `bootstrap gui/$UID`, used as the boot-doctor `restart_command`), `ops/launchd/ai.obsidian-brain.restic-backup.plist`, `ops/launchd/ai.obsidian-brain.restore-drill.plist`, `ops/README-backup.md`, plus a pytest that runs each shell script with a failing fake Python and a stub notifier and asserts one fail notice with `--no-repo-stats` and the right `--rc`.

### Task 4: vault-doctor `backup-freshness` check

Delegate: codex — one new module plus its test, a fixed contract (`scripts/vault_doctor_checks/__init__.py`), and a single pytest check command.

Files: `scripts/vault_doctor_checks/backup_freshness.py`, `tests/test_vault_doctor_backup_freshness.py`, `skills/vault-doctor/SKILL.md` (check count and one bullet).
Rows (all `confidence=0.0`, `apply` returns `unresolved`): no status file → no rows; `lastSnapshotEpoch` older than 36 h → `backup-stale`; `lastRestoreDrill` missing, older than 10 days or `ok` false → `drill-stale`; unreadable or malformed file → `status-unreadable`. Status path: `$OBSIDIAN_BRAIN_BACKUP_HOME/backup-status.json` or the default.

### Task 5: architecture, CHANGELOG, docs

Delegate: claude — `architecture.json` needs component ids and flows checked against code, then the render and smoke-test scripts.

### Task 6: live setup and evidence (after review, before the merge gate)

Delegate: claude — live machine, B2 and Discord.

1. Run `RESTIC_RUN_SOURCE=manual bash ops/backup-obsidian-brain.sh` from the branch, then the drill, under `env -i HOME=$HOME PATH=/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin`. Record the second backup's `data_added`.
2. One real forced failure to Discord (a bad env path), announced first. Every other forced failure uses the stub notifier.
3. After merge and the main checkout fast-forward: `ops/install-backup-launchd.sh`, `launchctl kickstart` both jobs once, register both in boot-doctor with `registry.py add`, run `/boot-doctor drift`.

Registration order: the scripts reach the main checkout only at merge, so the boot-doctor criterion is evidenced by the post-merge run; the criterion stays NEEDS-HUMAN at Phase 7 with the plan to do it immediately after merge.

## Failure modes (self-check classes)

1. **Fail-open paths.** `restic stats` failing must not fail the backup, but `restic backup` exit 3 (partial) must; tests for both. A missing `backup-meta.json`, a 0-byte restored DB (integrity says `ok`), a restore that matched no files and zero samples each fail the drill; one test each. Notifier crash or lost post never turns a failed job into success (the shell trap keys on Python's exit code alone); test.
2. **Exit codes.** One test per row of the exit table, both commands, asserting `$?` and the error-log line. Shell tests assert the wrapper keeps Python's exit code.
3. **Date boundaries.** Snapshot age uses epoch seconds from restic's RFC3339Nano `time` (Z and offset forms, 1-9 fraction digits), parsed in a way 3.9 accepts; tests with `2026-12-02T05:45:01.123456789-07:00` and a `Z` form. Age exactly at the limit passes; one second over fails.
4. **Doc counts.** README, CHANGELOG, SKILL.md check count and architecture numbers are counted from the code at commit time; the vault-doctor test asserts the registry count the SKILL.md states.
5. **Broken Markdown.** CHANGELOG entry inside `[Unreleased]`; SKILL.md bullet inside its list; markdownlint via preflight.
6. **Unrelated changes.** None planned; checked with `git diff --diff-filter=D --name-only origin/develop...HEAD`.
7. **Inputs.** Env file (live copy is the source of truth; test: missing, 0644, missing key, duplicate `export` on one line); config `vault_path` (test: missing key); live DB via `_default_db_path()` (tests set `OBSIDIAN_BRAIN_DB`; `_connect`'s pytest guard refuses the real DB); the status file (test: corrupt file is replaced, other keys kept); notifier path (test: missing notifier is a logged note, not a crash).

### Bypass routes

- **Drill passes on stale data:** a drill restoring a week-old snapshot. Cheapest input: no backup for 3 days. Test: snapshot 49 h old exits 7.
- **Drill passes on an empty or wrong DB:** restored DB is a fresh empty index (reindex repopulates `notes`). Test: `access_log` = 0 exits 9; `themes` lower than meta exits 9.
- **Meta and DB both truncated consistently:** meta says 10 rows and so does the DB, live has 24,943. Test: below 90% of live exits 9.
- **Byte check passes vacuously:** samples list empty. Test: exits 10.
- **Credentials leak to the notifier:** test asserts the stub notifier's logged env has no `RESTIC_`/`B2_` key, and that no argv to any process contains the password.
- **Tolerance skip rules:** live rows lower than restored (purge, `/consolidate --full`) is allowed; only restored < 90% of live fails. Test that a purge case passes.
