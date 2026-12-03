#!/bin/bash
# install-backup-launchd.sh [--only <label>]: install (or reinstall) the obsidian-brain
# backup launchd jobs (#356). Renders ops/launchd/<label>.plist with this checkout as
# __REPO__ and $HOME as __HOME__, writes it to ~/Library/LaunchAgents, then boots the job
# out and back in. Works whether or not the job is loaded, so boot-doctor uses
# `install-backup-launchd.sh --only <label>` as the restart_command.
#
# Run it from the main checkout (parked on develop), never from a worktree: the plist
# points at this checkout's ops/ scripts. It refuses (exit 64) a linked git worktree (its
# git dir differs from the common dir), or, without git, a path under .claude/worktrees/.
#
# Exit: 0 installed; 64 usage or a worktree; 1 a plist failed to render, lint or bootstrap.
# Overrides (tests): OBSIDIAN_BRAIN_LAUNCH_AGENTS_DIR, OBSIDIAN_BRAIN_LAUNCHCTL,
# OBSIDIAN_BRAIN_INSTALL_ANY_CHECKOUT=1 (install from a worktree anyway).
set -uo pipefail
umask 022

REPO="$(cd "$(dirname "$0")/.." && pwd -P)"
AGENTS="${OBSIDIAN_BRAIN_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
LAUNCHCTL="${OBSIDIAN_BRAIN_LAUNCHCTL:-launchctl}"
LABELS=(ai.obsidian-brain.restic-backup ai.obsidian-brain.restore-drill)

case "${1:-}" in
  "") ;;
  --only)
    [ $# -eq 2 ] || { echo "usage: $0 [--only <label>]" >&2; exit 64; }
    case " ${LABELS[*]} " in *" $2 "*) LABELS=("$2") ;; *) echo "unknown label $2" >&2; exit 64 ;; esac ;;
  *) echo "usage: $0 [--only <label>]" >&2; exit 64 ;;
esac

is_worktree() {
  local git_dir common_dir
  if [ "$(git -C "$REPO" rev-parse --is-inside-work-tree 2>/dev/null)" = true ] &&
      git_dir="$(git -C "$REPO" rev-parse --git-dir 2>/dev/null)" &&
      common_dir="$(git -C "$REPO" rev-parse --git-common-dir 2>/dev/null)" &&
      git_dir="$(cd "$REPO" && CDPATH= cd -- "$git_dir" && pwd -P)" &&
      common_dir="$(cd "$REPO" && CDPATH= cd -- "$common_dir" && pwd -P)"; then
    [ "$git_dir" != "$common_dir" ]
  else
    case "$REPO" in
      */.claude/worktrees/*) return 0 ;;
      *) return 1 ;;
    esac
  fi
}

if [ "${OBSIDIAN_BRAIN_INSTALL_ANY_CHECKOUT:-}" != 1 ] && is_worktree; then
  echo "refusing: $REPO is a worktree; run this from the main checkout" >&2
  exit 64
fi

BACKUP_HOME="${OBSIDIAN_BRAIN_BACKUP_HOME:-$HOME/.claude/obsidian-brain/backup}"
mkdir -p "$BACKUP_HOME" && chmod 700 "$BACKUP_HOME" || exit 1
mkdir -p "$AGENTS" || exit 1
DOMAIN="gui/$(id -u)"
for label in "${LABELS[@]}"; do
  src="$REPO/ops/launchd/$label.plist"
  dst="$AGENTS/$label.plist"
  tmp="$dst.tmp.$$"
  sed -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" "$src" >"$tmp" || { rm -f "$tmp"; exit 1; }
  if grep -q '__REPO__\|__HOME__' "$tmp"; then
    echo "$label: placeholders left after rendering" >&2; rm -f "$tmp"; exit 1
  fi
  if command -v plutil >/dev/null && ! plutil -lint -s "$tmp"; then
    echo "$label: plist failed plutil -lint" >&2; rm -f "$tmp"; exit 1
  fi
  mv -f "$tmp" "$dst" || exit 1
  "$LAUNCHCTL" bootout "$DOMAIN/$label" 2>/dev/null
  ok=""
  # bootstrap right after bootout can fail with error 5 while launchd finishes the bootout.
  for _ in 1 2 3; do
    if "$LAUNCHCTL" bootstrap "$DOMAIN" "$dst"; then ok=1; break; fi
    sleep 2
  done
  [ -n "$ok" ] || { echo "$label: launchctl bootstrap failed" >&2; exit 1; }
  echo "installed $label -> $dst"
done
