from datetime import date
from pathlib import Path

import pytest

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
