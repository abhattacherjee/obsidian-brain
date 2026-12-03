#!/bin/bash
# backup-obsidian-brain.sh: daily restic backup of the vault notes, the index DB and the
# config to b2:<bucket>:obsidian-brain (#356). launchd runs it as
# ai.obsidian-brain.restic-backup. The work is in hooks/vault_backup.py (backup); the
# failure alert is the EXIT trap in ops/backup-job-common.sh. Exit codes: see
# ops/README-backup.md. Manual run: RESTIC_RUN_SOURCE=manual bash ops/backup-obsidian-brain.sh
. "$(dirname "$0")/backup-job-common.sh"
run_job backup
