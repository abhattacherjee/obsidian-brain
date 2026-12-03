# Off-machine backup of the vault (#356)

Two launchd jobs back up the vault to its own restic repo on Backblaze B2 and prove the
backup restores. They reuse the restic notifier and Discord webhook that OpenClaw and
Wealth already use.

| Job | Label | When | Script |
|---|---|---|---|
| Backup | `ai.obsidian-brain.restic-backup` | daily 05:45 | `ops/backup-obsidian-brain.sh` |
| Restore drill | `ai.obsidian-brain.restore-drill` | Sunday 06:15 | `ops/restore-drill-obsidian-brain.sh` |

The slots avoid OpenClaw (00:30, 12:30), Wealth (03:30, 15:30, drill Sunday 04:30) and
Photography (07:00, drill Sunday 07:30). Both jobs share one lock, so a Mac that wakes
after both slots runs them one after the other.

## What is backed up

- A consistent copy of the index DB (`~/.claude/obsidian-brain-vault.db`), made with
  `VACUUM INTO` and checked before restic reads it: `integrity_check` must say `ok`, the
  copy must have pages, and the `notes`, `access_log`, `themes` and `theme_members` tables
  must exist. A plain copy of the live WAL-mode file could be torn.
- `backup-meta.json` next to the copy: row counts of the copy, the number of notes, and the
  sha256 of up to 5 notes older than a day. The drill checks the restore against it.
- The vault folder named by `vault_path` in `~/.claude/obsidian-brain-config.json`, minus
  `.DS_Store`, `*.tmp` (notes being written) and `.obsidian/workspace*.json`.
- `~/.claude/obsidian-brain-config.json`.

The notes matter most: the DB can be rebuilt from them with `/vault-reindex`, except
`access_log`, `themes` and `theme_members`, which exist nowhere else.

Not backed up: the rest of `~/.claude/obsidian-brain/` (caches, lessons state, scratch
files).

Retention: `restic forget --host obsidian-brain --keep-daily 7 --keep-weekly 4
--keep-monthly 6 --prune`. Every snapshot uses `--host obsidian-brain`, so `forget` cannot
touch another job's snapshots even in a shared repo.

## One-time setup

1. **Store the repo password off this Mac first.** Without it the backup cannot be
   opened. Copy `RESTIC_PASSWORD` from the env file below into 1Password.
2. Create `~/.config/restic/obsidian-brain.env`, mode 600:

   ```text
   export RESTIC_REPOSITORY=b2:<bucket>:obsidian-brain
   export RESTIC_PASSWORD=<a new strong passphrase>
   export B2_ACCOUNT_ID=<the existing B2 key id>
   export B2_ACCOUNT_KEY=<the existing B2 key>
   ```

   Only these four keys are accepted, each once, one per line. The job refuses the file if
   group or others can read it.
3. Create the repo once:
   `(set -a; . ~/.config/restic/obsidian-brain.env; restic init)`.
4. Check that `~/.config/restic/restic-notify.py` and `~/.config/restic/discord-webhook.url`
   exist (they come from OpenClaw).
5. From the main checkout (on `develop`, not a worktree), install both jobs:
   `bash ops/install-backup-launchd.sh`. It refuses a linked git worktree with exit 64.
6. Run each once by hand and check the Discord embeds:
   `RESTIC_RUN_SOURCE=manual bash ops/backup-obsidian-brain.sh`, then
   `RESTIC_RUN_SOURCE=manual bash ops/restore-drill-obsidian-brain.sh`.
7. Register both jobs with boot-doctor (`registry.py add`). The `restart_command` is
   `bash <main checkout>/ops/install-backup-launchd.sh --only <label>`, which works whether
   or not the job is loaded.

## The restore drill

It restores the latest snapshot into a private temp folder and fails when:

- the newest snapshot is older than 48 hours (`OBSIDIAN_BRAIN_BACKUP_MAX_AGE_HOURS`);
- the restored DB fails `integrity_check`, has no pages or misses a table, or
  `backup-meta.json` is missing;
- `access_log`, `themes` or `theme_members` is empty, differs from the count in
  `backup-meta.json`, or is under 90% of the live DB;
- the restored notes are under 90% of the live count, there are no sample notes, or a
  sample is not byte-identical to its recorded sha256.

The live tables may be smaller than the restore (`access_log` purges, `/consolidate
--full`): that passes. The temp folder is removed on every exit; if removal fails after a
pass, the drill exits 11.

## Exit codes and logs

The work is in `hooks/vault_backup.py`. Its log is `~/.claude/obsidian-brain/backup/backup.err.log`
or `restore-drill.err.log`, and its tail goes into the failure notice. launchd's own
output is in `launchd-backup.*.log` and `launchd-drill.*.log` in the same folder.

| Exit | Backup | Drill |
|---|---|---|
| 0 | done (restic exit 3, some files unreadable, posts a `partial` notice) | passed |
| 1 | unexpected error | same |
| 3 | env file, config, a setting or restic missing | same |
| 4 | no live DB | no live DB, or it cannot be read |
| 5 | DB copy failed its checks | - |
| 6 | `restic backup` failed | `restic restore` failed |
| 7 | `restic forget` failed | snapshot unreadable or too old |
| 8 | - | restored DB or `backup-meta.json` bad |
| 9 | - | row counts |
| 10 | - | notes |
| 11 | - | passed, but the temp folder was not removed |
| 75 | the other job held the lock for an hour | same |
| 124 | a restic call ran past `OBSIDIAN_BRAIN_BACKUP_RESTIC_LIMIT_S` (3600) | same |
| 127 | no `python3` on PATH | same |
| 143 | stopped by SIGTERM; restic was killed too | same |

Every non-zero exit posts a failure notice from the shell wrapper. Credentials never reach
the notifier: Python reads the env file and gives it to restic alone, and passes the repo
size to the notifier as a number.

## Status and vault-doctor

Each successful backup writes `lastSnapshotEpoch`, and each drill writes `lastRestoreDrill`,
to `~/.claude/obsidian-brain/backup/backup-status.json`. A failed drill writes `ok: false` with
its exit code and reason (a drill that finds the lock busy writes nothing).
`/vault-doctor --check backup-freshness` reports a backup older than 36 hours, or a drill that
is older than 10 days or did not pass, so a job that stopped running shows up even though it
sends no alert.
