"""Report stale restic backups and restore drills (#356)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import Issue, Result

NAME = "backup-freshness"
DESCRIPTION = "Check the freshness of the latest restic backup and restore drill"
DEFAULT_WINDOW_DAYS = 9999
SNAPSHOT_MAX_AGE_S = 36 * 3600
DRILL_MAX_AGE_S = 10 * 86400
_MAX_FUTURE_S = 300


def _issue(
    status_path: Path, kind: str, reason: str, age_s: float | None = None
) -> Issue:
    # The dispatcher uses this flag to skip repair prompts.
    extra = {"kind": kind, "unresolved": True}
    if age_s is not None:
        extra["age_h"] = age_s / 3600
    return Issue(
        check=NAME,
        note_path=str(status_path),
        project="",
        current_source="",
        proposed_source="",
        reason=f"{kind}: {reason}",
        confidence=0.0,
        extra=extra,
    )


def _epoch_age(epoch: object, now: float) -> tuple[float | None, str]:
    if type(epoch) is not int:
        return None, "is missing or is not an integer"
    if epoch > now + _MAX_FUTURE_S:
        return None, f"is more than {_MAX_FUTURE_S} seconds in the future"
    try:
        return now - epoch, ""
    except OverflowError:
        return None, "is out of range"


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not a JSON value")


def scan(
    vault_path: str,
    sessions_folder: str,
    insights_folder: str,
    days: int,
    project: str | None = None,
) -> list[Issue]:
    """Read machine-local backup status with fixed freshness limits."""
    backup_home = os.environ.get("OBSIDIAN_BRAIN_BACKUP_HOME")
    home = Path(backup_home) if backup_home else Path.home() / ".claude/obsidian-brain/backup"
    status_path = home / "backup-status.json"
    try:
        status = json.loads(
            status_path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant
        )
    except FileNotFoundError:
        backup_env = os.environ.get("OBSIDIAN_BRAIN_BACKUP_ENV")
        env_path = (
            Path(backup_env) if backup_env else Path.home() / ".config/restic/obsidian-brain.env"
        )
        if env_path.exists():
            return [_issue(status_path, "never-ran", "backup is configured but has no status file")]
        return []
    except (OSError, ValueError, RecursionError) as exc:
        return [_issue(status_path, "status-unreadable", f"could not read status: {exc}")]

    if not isinstance(status, dict):
        return [_issue(status_path, "status-unreadable", "status must be a JSON object")]

    now = time.time()
    issues = []
    age_s, problem = _epoch_age(status.get("lastSnapshotEpoch"), now)
    if age_s is None:
        issues.append(_issue(status_path, "backup-stale", f"lastSnapshotEpoch {problem}"))
    elif age_s > SNAPSHOT_MAX_AGE_S:
        reason = (
            f"newest snapshot is {age_s / 3600:.1f}h old "
            f"(limit {SNAPSHOT_MAX_AGE_S // 3600}h)"
        )
        issues.append(_issue(status_path, "backup-stale", reason, age_s))

    drill = status.get("lastRestoreDrill")
    if not isinstance(drill, dict):
        issues.append(_issue(status_path, "drill-stale", "lastRestoreDrill is missing or is not an object"))
    else:
        age_s, problem = _epoch_age(drill.get("epoch"), now)
        if age_s is None:
            issues.append(_issue(status_path, "drill-stale", f"lastRestoreDrill.epoch {problem}"))
        elif drill.get("ok") is not True:
            issues.append(_issue(status_path, "drill-stale", "last restore drill did not pass", age_s))
        elif age_s > DRILL_MAX_AGE_S:
            reason = (
                f"last restore drill is {age_s / 86400:.1f} days old "
                f"(limit {DRILL_MAX_AGE_S // 86400} days)"
            )
            issues.append(_issue(status_path, "drill-stale", reason, age_s))

    return issues


def apply(issues: list[Issue], backup_root: str) -> list[Result]:
    """Return unresolved results for this report-only check."""
    return [Result(check=NAME, note_path=issue.note_path, status="unresolved") for issue in issues]
