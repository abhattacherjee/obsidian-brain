"""Tests for the report-only restic backup check (#356)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS_DIR))

import vault_doctor_checks  # noqa: E402
import vault_doctor_checks.backup_freshness as bf  # noqa: E402

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def backup_paths(tmp_path, monkeypatch):
    home = tmp_path / "backup"
    home.mkdir()
    env_path = tmp_path / "restic.env"
    monkeypatch.setenv("OBSIDIAN_BRAIN_BACKUP_HOME", str(home))
    monkeypatch.setenv("OBSIDIAN_BRAIN_BACKUP_ENV", str(env_path))
    return home / "backup-status.json", env_path


@pytest.fixture
def fresh_status(monkeypatch):
    monkeypatch.setattr(bf.time, "time", lambda: NOW)
    return {
        "lastSnapshotEpoch": NOW - 3600,
        "lastRestoreDrill": {
            "epoch": NOW - 86400,
            "ok": True,
            "rows": {},
            "md_count": 1,
            "snapshot_age_h": 1.0,
        },
    }


def _scan(tmp_path):
    return bf.scan(str(tmp_path), "sessions", "insights", days=1, project="other")


def _write_status(path, status):
    path.write_text(json.dumps(status), encoding="utf-8")


def test_no_status_or_env_keeps_check_silent(tmp_path):
    assert _scan(tmp_path) == []


def test_env_without_status_reports_never_ran(tmp_path, backup_paths):
    status_path, env_path = backup_paths
    env_path.touch()

    [issue] = _scan(tmp_path)
    assert issue.extra["kind"] == "never-ran"
    assert issue.reason.startswith("never-ran:")
    assert issue.check == "backup-freshness"
    assert issue.note_path == str(status_path)
    assert issue.project == issue.current_source == issue.proposed_source == ""
    assert issue.confidence == 0.0
    assert issue.extra["unresolved"] is True


def test_status_read_error_reports_only_unreadable(tmp_path, backup_paths):
    status_path, _ = backup_paths
    status_path.mkdir()

    [issue] = _scan(tmp_path)
    assert issue.extra["kind"] == "status-unreadable"
    assert issue.reason.startswith("status-unreadable:")


@pytest.mark.parametrize(
    "contents", [b"{oops", b"[]", b"\xff", b'{"lastSnapshotEpoch": NaN}']
)
def test_invalid_status_reports_only_unreadable(tmp_path, backup_paths, contents):
    status_path, _ = backup_paths
    status_path.write_bytes(contents)

    [issue] = _scan(tmp_path)
    assert issue.extra["kind"] == "status-unreadable"


def test_fresh_status_without_env_is_clean(tmp_path, backup_paths, fresh_status):
    status_path, _ = backup_paths
    _write_status(status_path, fresh_status)

    assert _scan(tmp_path) == []


def test_missing_status_keys_report_both_stale_rows(tmp_path, backup_paths):
    status_path, _ = backup_paths
    _write_status(status_path, {})

    issues = _scan(tmp_path)
    assert [issue.extra["kind"] for issue in issues] == ["backup-stale", "drill-stale"]
    assert all("age_h" not in issue.extra for issue in issues)


def test_snapshot_age_boundary(tmp_path, backup_paths, fresh_status):
    status_path, _ = backup_paths
    fresh_status["lastSnapshotEpoch"] = NOW - 36 * 3600
    _write_status(status_path, fresh_status)
    assert _scan(tmp_path) == []

    fresh_status["lastSnapshotEpoch"] -= 1
    _write_status(status_path, fresh_status)
    [issue] = _scan(tmp_path)
    assert issue.extra["kind"] == "backup-stale"
    assert issue.extra["age_h"] == pytest.approx(36 + 1 / 3600)
    assert issue.reason == "backup-stale: newest snapshot is 36.0h old (limit 36h)"


@pytest.mark.parametrize("epoch", [True, str(NOW), float(NOW), NOW + 301])
def test_invalid_snapshot_epoch(tmp_path, backup_paths, fresh_status, epoch):
    status_path, _ = backup_paths
    fresh_status["lastSnapshotEpoch"] = epoch
    _write_status(status_path, fresh_status)

    [issue] = _scan(tmp_path)
    assert issue.extra["kind"] == "backup-stale"
    assert "age_h" not in issue.extra


def test_future_epochs_within_tolerance_are_fresh(tmp_path, backup_paths, fresh_status):
    status_path, _ = backup_paths
    fresh_status["lastSnapshotEpoch"] = NOW + 300
    fresh_status["lastRestoreDrill"]["epoch"] = NOW + 300
    _write_status(status_path, fresh_status)

    assert _scan(tmp_path) == []


@pytest.mark.parametrize(
    "drill", [[], {"ok": True}, {"epoch": False, "ok": True}, {"epoch": NOW + 301, "ok": True}]
)
def test_invalid_restore_drill_record(tmp_path, backup_paths, fresh_status, drill):
    status_path, _ = backup_paths
    fresh_status["lastRestoreDrill"] = drill
    _write_status(status_path, fresh_status)

    [issue] = _scan(tmp_path)
    assert issue.extra["kind"] == "drill-stale"
    assert "age_h" not in issue.extra


@pytest.mark.parametrize("ok", [False, 1, "true", None])
def test_restore_drill_requires_true(tmp_path, backup_paths, fresh_status, ok):
    status_path, _ = backup_paths
    fresh_status["lastRestoreDrill"]["ok"] = ok
    _write_status(status_path, fresh_status)

    [issue] = _scan(tmp_path)
    assert issue.extra["kind"] == "drill-stale"
    assert issue.extra["age_h"] == 24.0
    assert issue.reason == "drill-stale: last restore drill did not pass"


def test_restore_drill_age_boundary(tmp_path, backup_paths, fresh_status):
    status_path, _ = backup_paths
    fresh_status["lastRestoreDrill"]["epoch"] = NOW - 10 * 86400
    _write_status(status_path, fresh_status)
    assert _scan(tmp_path) == []

    fresh_status["lastRestoreDrill"]["epoch"] -= 1
    _write_status(status_path, fresh_status)
    [issue] = _scan(tmp_path)
    assert issue.extra["kind"] == "drill-stale"
    assert issue.extra["age_h"] == pytest.approx(240 + 1 / 3600)


def test_apply_returns_one_unresolved_result_per_issue(tmp_path, backup_paths):
    status_path, _ = backup_paths
    _write_status(status_path, {})
    issues = _scan(tmp_path)
    backup_root = tmp_path / "doctor-backups"

    results = bf.apply(issues, str(backup_root))

    # Compare fields, not Result instances: test_vault_doctor.py reloads vault_doctor_checks,
    # so on the same xdist worker bf's Result can be a different class from the package's.
    fields = [(r.check, r.note_path, r.status, r.backup_path, r.error) for r in results]
    assert fields == [(bf.NAME, issue.note_path, "unresolved", None, None) for issue in issues]
    assert len(results) == 2
    assert not backup_root.exists()
    assert status_path.read_text(encoding="utf-8") == "{}"


def test_registry_discovers_backup_freshness_in_default_sweep():
    assert vault_doctor_checks.get_check("backup-freshness") is bf
    assert len(vault_doctor_checks.list_checks()) == 14
    default_checks = vault_doctor_checks.all_checks()
    assert bf in default_checks
    assert len(default_checks) == 10
