import json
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


@pytest.fixture
def buildable(fixture_index, tmp_path, monkeypatch):
    notes, db = fixture_index
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv(obsidian_utils.WORKER_ENV_VAR, raising=False)
    config = {
        "vault_path": str(notes.parent), "timeline_enabled": True, "timeline_lines": 40,
        "timeline_max_calls": 8,
    }
    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: config)
    monkeypatch.setattr(timeline, "_run_llm", lambda *args: (
        '[{"period": "2026-12-01", "line": "Built."}]', None))
    return config, db


BUILD = ["build", "test", "--today", "2026-12-10", "--budget", "1"]


def test_build_and_forget_exit_zero(buildable, capsys):
    config, db = buildable
    assert timeline_cli.main(BUILD) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert json.loads(out)["built"] == 1
    assert timeline_cli.main(["forget", "test", "2026-12-01"]) == 0
    assert capsys.readouterr().out == "Deleted 1 rollup(s).\n"
    assert timeline_cli.main(["forget", "test", "2026-12-01"]) == 0
    assert capsys.readouterr().out == "Deleted 0 rollup(s).\n"
    config["timeline_enabled"] = False
    assert timeline_cli.main(BUILD) == 0
    assert json.loads(capsys.readouterr().out)["skipped_reason"] == "disabled"


def test_build_passes_its_options_on(monkeypatch):
    seen = []
    monkeypatch.setattr(timeline, "build_rollups", lambda *args: seen.append(args) or {})
    assert timeline_cli.main([*BUILD, "--max-calls", "2", "--force"]) == 0
    assert timeline_cli.main(["build", "--", "-odd-name"]) == 0
    assert [args[1:] for args in seen] == [
        ("test", date(2026, 12, 10), 1, 2, True), ("-odd-name", None, None, None, False)]


def test_failed_model_call_still_exits_zero(buildable, monkeypatch, capsys):
    monkeypatch.setattr(timeline, "_run_llm", lambda *args: (None, "haiku_timeout"))
    assert timeline_cli.main(BUILD) == 0
    assert json.loads(capsys.readouterr().out)["reasons"] == {"haiku_timeout": 1}


def test_build_and_forget_exit_one(buildable, monkeypatch, capsys):
    config, db = buildable
    assert timeline_cli.main(BUILD) == 0
    capsys.readouterr()
    with timeline._project_lock("test") as locked:
        assert locked
        assert timeline_cli.main(["forget", "test", "2026-12-01"]) == 1
    assert capsys.readouterr().err == "build in progress, try again\n"
    assert "2026-12-01" in timeline.timeline_store.load_rows(db, "test")
    config["vault_path"] = ""
    assert timeline_cli.main(BUILD) == 1
    assert "Timeline build failed: vault folder not found" in capsys.readouterr().err

    def broken(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(timeline.timeline_store, "load_rows", broken)
    assert timeline_cli.main(["forget", "test", "2026-12-01"]) == 1
    assert "Timeline forget failed: disk gone" in capsys.readouterr().err


@pytest.mark.parametrize("args", [
    ["build"], ["build", "p", "--max-calls", "0"], ["build", "p", "--budget", "x"],
    ["build", "p", "--today", "2026-13-01"], ["forget", "p"], ["forget", "p", "../../x"],
    ["forget", "p", "2026-13"],
])
def test_bad_build_and_forget_arguments_run_no_query(args, monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("a connection was opened")

    monkeypatch.setattr(timeline.vault_index, "connect_read_only", unexpected)
    monkeypatch.setattr(timeline.vault_index, "_connect", unexpected)
    with pytest.raises(SystemExit) as exc:
        timeline_cli.main(args)
    assert exc.value.code == 2
