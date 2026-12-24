"""Exercise the Timeline through the /recall context brief."""

import json
import os
import re
import sqlite3
import sys
from contextlib import closing

import obsidian_utils
import pytest
import timeline
import vault_index


@pytest.fixture(autouse=True)
def _feature_off_by_default(tmp_path_factory, monkeypatch):
    # Never read the developer's real config: the feature is off unless a test
    # calls _enable, which overrides this.
    config_path = tmp_path_factory.mktemp("timeline-off") / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(obsidian_utils, "_CONFIG_PATH", config_path)


def _write_note(path, note_type, sid, day, project, summary, extras=""):
    path.write_text(
        f"---\ntype: {note_type}\ndate: {day}\nsession_id: {sid}\n"
        f"project: {project}\nstatus: summarized\n{extras}---\n\n"
        f"# Title\n\n## Summary\n{summary}\n",
        encoding="utf-8",
    )


def _snapshots(sessions, sid, day, project, items):
    for time, summary in items:
        _write_note(
            sessions / f"{day}-demo-{sid}-snapshot-{time}.md",
            "claude-snapshot", sid, day, project, summary,
        )


def _vault(root, count=6, project="demo"):
    sessions = root / "claude-sessions"
    sessions.mkdir(parents=True)
    (root / "claude-insights").mkdir()
    for i in range(7 - count, 7):
        day = f"2026-04-{i:02d}"
        _write_note(
            sessions / f"{day}-demo-s{i}.md", "claude-session", f"s{i}",
            day, project, f"Completed session {i}.",
            extras="duration_minutes: 30\ngit_branch: develop\n",
        )
    _snapshots(sessions, "s6", "2026-04-06", project, [
        ("100000", "Recorded the initial checkpoint."),
        ("120000", "Reviewed the implementation and recorded a detailed checkpoint with enough text to test truncation."),
        ("150000", "Verified the final checkpoint.\n\n## Key context that may be lost (summary)\n- Keep the final result.\n- Preserve the earlier context."),
    ])
    # A recent session that is not the newest also has a snapshot.
    _snapshots(sessions, "s4", "2026-04-04", project, [
        ("090000", "Checked the earlier branch state."),
    ])
    # The fifth-newest session, the last one the brief lists, has one too.
    _snapshots(sessions, "s2", "2026-04-02", project, [
        ("080000", "Noted the oldest listed session state."),
    ])
    return root


def _brief(vault):
    return obsidian_utils.build_context_brief(
        str(vault), "claude-sessions", "claude-insights", "demo",
    )


def _section(output):
    return output.split("<<<OB_CONTEXT_BRIEF>>>", 1)[1].split(
        "<<<OB_LOAD_MANIFEST>>>", 1
    )[0]


# Captured separately from the unchanged build_context_brief for each vault.
BASELINE_5 = """
## Project Context: demo

### Last Session (2026-04-06)
Completed session 6.

### Previous Session (2026-04-05)
Completed session 5.

### Curated Insights
No curated insights yet for this project.

### Recent Session History
| # | Date | Duration | Title | Branch |
|---|------|----------|-------|--------|
| 1 | 2026-04-06 | 30m | Completed session 6. | develop |
|   | ↳ 10:00:00 |  |   Recorded the initial checkpoint. | — |
|   | ↳ 12:00:00 |  |   Reviewed the implementation and recorded a detailed checkpoint with enough text  | — |
|   | ↳ 15:00:00 |  |   Verified the final checkpoint. | — |
| 2 | 2026-04-05 | 30m | Completed session 5. | develop |
| 3 | 2026-04-04 | 30m | Completed session 4. | develop |
|   | ↳ 09:00:00 |  |   Checked the earlier branch state. | — |
| 4 | 2026-04-03 | 30m | Completed session 3. | develop |
| 5 | 2026-04-02 | 30m | Completed session 2. | develop |
|   | ↳ 08:00:00 |  |   Noted the oldest listed session state. | — |

"""

BASELINE_6 = """
## Project Context: demo

### Last Session (2026-04-06)
Completed session 6.

### Previous Session (2026-04-05)
Completed session 5.

### Curated Insights
No curated insights yet for this project.

### Recent Session History
| # | Date | Duration | Title | Branch |
|---|------|----------|-------|--------|
| 1 | 2026-04-06 | 30m | Completed session 6. | develop |
|   | ↳ 10:00:00 |  |   Recorded the initial checkpoint. | — |
|   | ↳ 12:00:00 |  |   Reviewed the implementation and recorded a detailed checkpoint with enough text  | — |
|   | ↳ 15:00:00 |  |   Verified the final checkpoint. | — |
| 2 | 2026-04-05 | 30m | Completed session 5. | develop |
| 3 | 2026-04-04 | 30m | Completed session 4. | develop |
|   | ↳ 09:00:00 |  |   Checked the earlier branch state. | — |
| 4 | 2026-04-03 | 30m | Completed session 3. | develop |
| 5 | 2026-04-02 | 30m | Completed session 2. | develop |
|   | ↳ 08:00:00 |  |   Noted the oldest listed session state. | — |

"""

BASELINE_6_CASE = """
## Project Context: demo

### Last Session (2026-04-06)
Completed session 6.

### Previous Session (2026-04-05)
Completed session 5.

### Curated Insights
No curated insights yet for this project.

### Recent Session History
| # | Date | Duration | Title | Branch |
|---|------|----------|-------|--------|
| 1 | 2026-04-06 | 30m | Completed session 6. | develop |
|   | ↳ 10:00:00 |  |   Recorded the initial checkpoint. | — |
|   | ↳ 12:00:00 |  |   Reviewed the implementation and recorded a detailed checkpoint with enough text  | — |
|   | ↳ 15:00:00 |  |   Verified the final checkpoint. | — |
| 2 | 2026-04-05 | 30m | Completed session 5. | develop |
| 3 | 2026-04-04 | 30m | Completed session 4. | develop |
|   | ↳ 09:00:00 |  |   Checked the earlier branch state. | — |
| 4 | 2026-04-03 | 30m | Completed session 3. | develop |
| 5 | 2026-04-02 | 30m | Completed session 2. | develop |
|   | ↳ 08:00:00 |  |   Noted the oldest listed session state. | — |

"""


def _enable(tmp_path, monkeypatch, lines=40):
    config_path = tmp_path / "timeline-config.json"
    config_path.write_text(
        json.dumps({"timeline_enabled": True, "timeline_lines": lines}),
        encoding="utf-8",
    )
    monkeypatch.setattr(obsidian_utils, "_CONFIG_PATH", config_path)


def _raise_render(*args, **kwargs):
    raise RuntimeError("forced render failure")


def _timeline_lines(output):
    section = _section(output)
    assert "### Timeline" in section
    assert "### Recent Session History" not in section
    assert [line for line in section.splitlines() if line.startswith("### ")][-1].startswith(
        "### Timeline"
    )
    return section.split("### Timeline", 1)[1].splitlines()


def test_timeline_replaces_table(tmp_path, monkeypatch):
    _enable(tmp_path, monkeypatch)
    lines = _timeline_lines(_brief(_vault(tmp_path / "vault")))
    assert 0 < sum(line.startswith("- ") for line in lines) <= 40
    # Every session has its own line: one link per session, not just one line.
    block = "\n".join(lines)
    for i in range(1, 7):
        assert f"[[2026-04-0{i}-demo-s{i}]]" in block


def test_table_unchanged_with_five_sessions(tmp_path, monkeypatch):
    _enable(tmp_path, monkeypatch)
    assert _section(_brief(_vault(tmp_path / "vault", 5))) == BASELINE_5


def test_table_unchanged_when_disabled(tmp_path):
    assert _section(_brief(_vault(tmp_path / "vault"))) == BASELINE_6


def test_table_unchanged_when_render_raises(tmp_path, monkeypatch):
    _enable(tmp_path, monkeypatch)
    monkeypatch.setattr(timeline, "render", _raise_render)
    assert _section(_brief(_vault(tmp_path / "vault"))) == BASELINE_6


def test_table_unchanged_when_timeline_import_fails(tmp_path, monkeypatch):
    _enable(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "timeline", None)
    assert _section(_brief(_vault(tmp_path / "vault"))) == BASELINE_6


def test_table_unchanged_when_ensure_index_fails(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("forced index failure")

    _enable(tmp_path, monkeypatch)
    monkeypatch.setattr(vault_index, "ensure_index", fail)
    section = _section(_brief(_vault(tmp_path / "vault")))
    assert "### Recent Session History" in section
    assert "### Timeline" not in section


def test_case_variant_project_table_unchanged(tmp_path):
    vault = _vault(tmp_path / "vault", project="Demo")
    assert _section(_brief(vault)) == BASELINE_6_CASE
    # The next brief can use the index populated by the first.
    assert _section(_brief(vault)) == BASELINE_6_CASE


def _session_manifest(output):
    manifest = output.split("<<<OB_LOAD_MANIFEST>>>", 1)[1].split(
        "<<<OB_MOST_RECENT_SESSION_PATH>>>", 1
    )[0]
    return [
        line for line in manifest.splitlines()
        if line.startswith(("full_session_", "summary_session_", "snapshot_count:", "snapshot:", "  "))
    ]


def test_manifest_same_in_all_cases(tmp_path, monkeypatch):
    six = _vault(tmp_path / "six")
    five = _vault(tmp_path / "five", 5)

    def brief(vault, db_name):
        # One fresh DB per vault and call group, so no brief reuses another's index.
        monkeypatch.setenv("OBSIDIAN_BRAIN_DB", str(tmp_path / db_name))
        return _brief(vault)

    disabled_six = _session_manifest(brief(six, "disabled-six.db"))
    disabled_five = _session_manifest(brief(five, "disabled-five.db"))
    for manifest in (disabled_six, disabled_five):
        assert "snapshot_count: 3" in manifest
        assert sum(line.startswith("snapshot:") for line in manifest) == 3
        assert "  - Keep the final result." in manifest
        assert "  - Preserve the earlier context." in manifest

    _enable(tmp_path, monkeypatch)
    enabled_six = brief(six, "enabled-six.db")
    enabled_five = brief(five, "enabled-five.db")
    assert "### Timeline" in _section(enabled_six)
    assert "### Recent Session History" in _section(enabled_five)
    assert "### Timeline" not in _section(enabled_five)
    assert _session_manifest(enabled_six) == disabled_six
    assert _session_manifest(enabled_five) == disabled_five
    monkeypatch.setattr(timeline, "render", _raise_render)
    assert _session_manifest(brief(six, "raising-six.db")) == disabled_six


def test_snapshot_rows_nested_under_session_line(tmp_path, monkeypatch):
    _enable(tmp_path, monkeypatch)
    lines = _timeline_lines(_brief(_vault(tmp_path / "vault")))
    newest = next(
        i for i, line in enumerate(lines)
        if line.startswith("- 2026-04-06 — ") and line.endswith("[[2026-04-06-demo-s6]]")
    )
    # The trailing space in the middle row is part of the original 80-character cut.
    assert lines[newest + 1:newest + 4] == [
        "  - ↳ 10:00:00 Recorded the initial checkpoint.",
        "  - ↳ 12:00:00 Reviewed the implementation and recorded a detailed checkpoint with enough text ",
        "  - ↳ 15:00:00 Verified the final checkpoint.",
    ]
    # The third-newest session keeps its one snapshot directly under its own line.
    third = next(
        i for i, line in enumerate(lines)
        if line.startswith("- 2026-04-04 — ") and line.endswith("[[2026-04-04-demo-s4]]")
    )
    assert lines[third + 1] == "  - ↳ 09:00:00 Checked the earlier branch state."
    assert not lines[third + 2].startswith("  - ↳ ")
    # The fifth-newest session keeps its snapshot directly under its own line.
    fifth = next(
        i for i, line in enumerate(lines)
        if line.startswith("- 2026-04-02 — ") and line.endswith("[[2026-04-02-demo-s2]]")
    )
    assert lines[fifth + 1] == "  - ↳ 08:00:00 Noted the oldest listed session state."
    assert sum(line.startswith("  - ↳ ") for line in lines) == 5


def test_snapshot_rows_outside_budget(tmp_path, monkeypatch):
    _enable(tmp_path, monkeypatch, lines=6)
    lines = _timeline_lines(_brief(_vault(tmp_path / "vault")))
    assert sum(line.startswith("- ") for line in lines) == 6
    assert sum(line.startswith("  - ↳ ") for line in lines) == 5


def _vault_twelve(root, project="demo"):
    # 12 sessions on 12 distinct days of one month; the newest has 3 snapshots.
    sessions = root / "claude-sessions"
    sessions.mkdir(parents=True)
    (root / "claude-insights").mkdir()
    for i in range(1, 13):
        day = f"2026-04-{i:02d}"
        _write_note(
            sessions / f"{day}-demo-s{i}.md", "claude-session", f"s{i}",
            day, project, f"Completed session {i}.",
        )
    _snapshots(sessions, "s12", "2026-04-12", project, [
        ("100000", "First checkpoint."),
        ("110000", "Second checkpoint."),
        ("120000", "Third checkpoint."),
    ])
    return root


def _covers_day(line, day):
    """True when a top-level line is the session on, or a range covering, 2026-04-<day>."""
    if line.startswith(f"- 2026-04-{day:02d} — "):
        return True
    ranged = re.search(r"\(Apr (\d+)[–-](\d+)\)", line)
    return bool(ranged) and int(ranged.group(1)) <= day <= int(ranged.group(2))


def test_budget_groups_sessions(tmp_path, monkeypatch):
    _enable(tmp_path, monkeypatch, lines=4)
    lines = _timeline_lines(_brief(_vault_twelve(tmp_path / "vault")))
    top = [line for line in lines if line.startswith("- ")]
    assert 0 < len(top) <= 4
    assert any(" sessions — " in line for line in top)
    # The lines account for all 12 sessions, and the newest period is shown.
    total = 0
    for line in top:
        grouped = re.search(r" · (\d+) sessions — ", line)
        total += int(grouped.group(1)) if grouped else 1
    assert total == 12
    assert any(_covers_day(line, 12) for line in top)


def test_grouped_session_snapshots_not_printed(tmp_path, monkeypatch):
    # Spec 8.1: snapshot rows print only under a session's own line. At
    # budget 4 the 12 sessions fall into week groups, so the newest session
    # (2026-04-12, 3 snapshots) sits inside a grouped line.
    _enable(tmp_path, monkeypatch, lines=4)
    output = _brief(_vault_twelve(tmp_path / "vault"))
    lines = _timeline_lines(output)
    assert not any(line.endswith("[[2026-04-12-demo-s12]]") for line in lines)
    assert not any(line.startswith("  - ↳ ") for line in lines)
    top = [line for line in lines if line.startswith("- ")]
    assert any(_covers_day(line, 12) for line in top)
    assert "snapshot_count: 3" in _session_manifest(output)


def _access_log_count():
    with closing(sqlite3.connect(os.environ["OBSIDIAN_BRAIN_DB"])) as conn:
        return conn.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]


def _access_rows_after_second_brief(vault):
    # The first brief creates the index; the brief logs access only once the
    # DB exists, so the second brief is the one that writes rows.
    _brief(vault)
    before = _access_log_count()
    _brief(vault)
    return _access_log_count() - before


def test_no_extra_access_log_rows(tmp_path, monkeypatch):
    disabled_rows = _access_rows_after_second_brief(_vault(tmp_path / "disabled"))
    # Positive control: the brief logs the two newest sessions today.
    assert disabled_rows == 2
    monkeypatch.setenv("OBSIDIAN_BRAIN_DB", str(tmp_path / "enabled.db"))
    _enable(tmp_path, monkeypatch)
    vault = _vault(tmp_path / "enabled")
    enabled_rows = _access_rows_after_second_brief(vault)
    assert "### Timeline" in _section(_brief(vault))
    assert enabled_rows == disabled_rows
