#!/bin/bash
# restore-drill-obsidian-brain.sh: weekly proof that the latest obsidian-brain restic
# snapshot restores (#356). launchd runs it as ai.obsidian-brain.restore-drill. The work is
# in hooks/vault_backup.py (drill); the failure alert is the EXIT trap in
# ops/backup-job-common.sh. Exit codes: see ops/README-backup.md.
# Manual run: RESTIC_RUN_SOURCE=manual bash ops/restore-drill-obsidian-brain.sh
. "$(dirname "$0")/backup-job-common.sh"
run_job drill
