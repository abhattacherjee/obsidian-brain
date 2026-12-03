# backup-job-common.sh: sourced by ops/backup-obsidian-brain.sh and
# ops/restore-drill-obsidian-brain.sh (#356). Not executable on its own.
#
# run_job <backup|drill> runs hooks/vault_backup.py and keeps its exit code. All the work
# and the success notice are in Python. This file owns the failure notice: `trap finish
# EXIT` posts --outcome fail on any non-zero exit, so a Python crash, a missing
# interpreter (127) or an early exit still alerts. Python never sends a fail notice, so
# there is one alert per failure. The notifier uses the job's interpreter when available
# and falls back to python3 from PATH otherwise.
#
# This shell never reads the restic env file, so the notifier never sees credentials, and
# every fail notice passes --no-repo-stats (without it the notifier runs `restic stats` on
# the OpenClaw repo).
#
# SIGTERM, SIGHUP and SIGINT (launchctl bootout, logout) are forwarded to Python, which
# kills the running restic process group and exits 143.
#
# Overrides: OBSIDIAN_BRAIN_BACKUP_PYTHON (default python3 from PATH),
# OBSIDIAN_BRAIN_RESTIC_NOTIFY, OBSIDIAN_BRAIN_BACKUP_HOME, RESTIC_RUN_SOURCE=manual.

set -uo pipefail
umask 077

OB_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
OB_PY="${OBSIDIAN_BRAIN_BACKUP_PYTHON:-python3}"
OB_NOTIFY="${OBSIDIAN_BRAIN_RESTIC_NOTIFY:-$HOME/.config/restic/restic-notify.py}"
OB_HOME="${OBSIDIAN_BRAIN_BACKUP_HOME:-$HOME/.claude/obsidian-brain/backup}"
OB_CHILD=""
OB_ERRLOG=""
OB_NOUN=""

ob_notify_fail() { # rc
  local rc="$1" source=scheduled notify_py="$OB_PY" args=()
  [ "${RESTIC_RUN_SOURCE:-}" = manual ] && source=manual
  if [ ! -f "$OB_NOTIFY" ]; then
    echo "obsidian-brain backup: no notifier at $OB_NOTIFY; this failure (exit $rc) was NOT reported" >&2
    return 0
  fi
  [ -n "$OB_NOUN" ] && args+=(--noun "$OB_NOUN")
  [ -s "$OB_ERRLOG" ] && args+=(--err-tail-file "$OB_ERRLOG")
  command -v "$notify_py" >/dev/null || notify_py=python3
  if ! "$notify_py" "$OB_NOTIFY" --outcome fail --rc "$rc" --duration-s "$SECONDS" \
      --source "$source" --label "Obsidian Brain" --footer-path "~/.claude/obsidian-brain" \
      --no-repo-stats ${args[@]+"${args[@]}"}; then
    echo "obsidian-brain backup: the notifier failed; this failure (exit $rc) may NOT be reported" >&2
  fi
}

ob_finish() {
  local rc=$?
  trap - EXIT
  [ "$rc" -eq 0 ] || ob_notify_fail "$rc"
  exit "$rc"
}

ob_forward() {
  [ -n "$OB_CHILD" ] && kill -TERM "$OB_CHILD" 2>/dev/null
  return 0
}

run_job() { # backup|drill
  local rc
  case "$1" in
    backup) OB_ERRLOG="$OB_HOME/backup.err.log" ;;
    drill) OB_ERRLOG="$OB_HOME/restore-drill.err.log"; OB_NOUN="Restore drill" ;;
    *) echo "run_job: backup or drill" >&2; exit 64 ;;
  esac
  trap ob_finish EXIT
  trap ob_forward TERM HUP INT
  "$OB_PY" "$OB_REPO/hooks/vault_backup.py" "$1" </dev/null &
  OB_CHILD=$!
  # `wait` returns early when a trapped signal arrives; keep waiting for the real exit code.
  while :; do
    wait "$OB_CHILD"
    rc=$?
    kill -0 "$OB_CHILD" 2>/dev/null || break
  done
  exit "$rc"
}
