from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

import obsidian_utils
import timeline
import timeline_cli


@pytest.fixture
def fixture_index(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    notes = vault / "claude-sessions"
    notes.mkdir(parents=True)
    for number in range(6):
        (notes / f"2026-12-01-test-{number}.md").write_text(
            "---\ntype: claude-session\nproject: Test\ndate: 2026-12-01\n---\n"
            f"## Summary\n\nSession {number}.\n", encoding="utf-8",
        )
    db = str(tmp_path / "index.db")
    timeline.vault_index.ensure_index(str(vault), ["claude-sessions"], db_path=db)
    monkeypatch.setenv("OBSIDIAN_BRAIN_DB", db)
    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: {
        "timeline_enabled": True, "timeline_lines": 40,
    })
    return notes, db


def test_show_and_status(fixture_index, capsys):
    assert timeline_cli.main(["show", "test", "--today", "2026-12-01", "--budget", "4"]) == 0
    view = capsys.readouterr().out
    assert "### Timeline — 6 sessions" in view
    assert len([line for line in view.splitlines() if line.startswith("- ")]) == 4

    assert timeline_cli.main(["status", "TEST"]) == 0
    assert "fresh: 0" in capsys.readouterr().out
    assert timeline_cli.main(["status", "unknown"]) == 0
    assert "Nothing to show" in capsys.readouterr().out
    assert timeline_cli.main(["show", "unknown"]) == 0
    assert "Nothing to show" in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ["unknown"], ["show", "test", "--budget", "0"], ["show", "test", "--budget", "bad"],
    ["show", "test", "--today", "bad"],
])
def test_bad_arguments_exit_two(args):
    with pytest.raises(SystemExit) as exc:
        timeline_cli.main(args)
    assert exc.value.code == 2


@pytest.mark.parametrize("command", ["show", "status"])
def test_corrupt_index_exit_one(tmp_path, monkeypatch, capsys, command):
    db = tmp_path / "bad.db"
    db.write_text("not a SQLite index", encoding="utf-8")
    monkeypatch.setenv("OBSIDIAN_BRAIN_DB", str(db))
    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: {
        "timeline_enabled": True, "timeline_lines": 40,
    })
    assert timeline_cli.main([command, "test"]) == 1
    assert "failed" in capsys.readouterr().err


def test_show_leaves_unindexed_notes_out(fixture_index, monkeypatch):
    notes, db = fixture_index
    Path(notes / "unindexed.md").write_text("## Summary\n\nPending sync.", encoding="utf-8")

    def unexpected_sync(*args, **kwargs):
        pytest.fail("show called ensure_index")

    monkeypatch.setattr(timeline.vault_index, "ensure_index", unexpected_sync)
    before = Path(db).read_bytes()
    assert "Pending sync" not in timeline_cli.run_show("test", today=date(2026, 12, 1))
    assert "Pending sync" not in timeline.render(db, "test", today=date(2026, 12, 1))
    assert Path(db).read_bytes() == before


@pytest.mark.parametrize(("bad_date", "valid_sessions"), [
    ("", 5), ("", 6), ("2026-12-1", 6), ("2026-12-01T10:00", 6),
])
def test_malformed_session_date_does_not_count_toward_minimum(fixture_index, bad_date, valid_sessions):
    notes, db = fixture_index
    if valid_sessions == 5:
        (notes / "2026-12-01-test-5.md").unlink()
    invalid = notes / "malformed.md"
    invalid.write_text(
        f"---\ntype: claude-session\nproject: Test\ndate: {bad_date}\n---\n"
        "## Summary\n\nMalformed date should be skipped.\n",
        encoding="utf-8",
    )
    timeline.vault_index.ensure_index(str(notes.parent), [notes.name], db_path=db)
    with closing(timeline.vault_index.connect_read_only(db)) as conn:
        assert conn.execute("SELECT date FROM notes WHERE path = ?", (str(invalid),)).fetchone() == (bad_date,)
    result = timeline.render(db, "test", today=date(2026, 12, 1))
    if valid_sessions == 5:
        assert result == ""
    else:
        assert result.startswith("### Timeline — 6 sessions")
        assert "Malformed date" not in result
    assert timeline_cli.run_show("test", today=date(2026, 12, 1), db_path=db) == result


def test_timeline_reads_config_without_cache_or_chmod(tmp_path, fixture_index, monkeypatch):
    _, db = fixture_index
    config = tmp_path / "timeline-config.json"
    config.write_text("{}", encoding="utf-8")
    config.chmod(0o644)
    monkeypatch.setattr(obsidian_utils, "_CONFIG_PATH", config)
    monkeypatch.setattr(timeline, "load_config", obsidian_utils.load_config)

    def cache_access(*args, **kwargs):
        pytest.fail("read-only config used the session cache")

    monkeypatch.setattr(obsidian_utils, "cache_get", cache_access)
    monkeypatch.setattr(obsidian_utils, "cache_set", cache_access)

    settings = obsidian_utils.load_config(read_only=True)
    assert settings["timeline_enabled"] is False
    assert settings["timeline_lines"] == 40
    assert settings["timeline_max_calls"] == 8
    assert timeline.render(db, "test") == ""
    config.write_text('{"timeline_enabled": true}', encoding="utf-8")
    assert "6 sessions" in timeline.render(db, "test", today=date(2026, 12, 1))
    assert config.stat().st_mode & 0o777 == 0o644
