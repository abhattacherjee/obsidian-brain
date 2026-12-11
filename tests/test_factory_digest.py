"""Factory snapshots and subprocess responses are local to each test."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

import factory_digest as digest
import obsidian_utils


NOW = datetime(2026, 12, 3, 2, 1, tzinfo=timezone.utc)


def stamp(seconds=0):
    return (NOW + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def lane(repo="brain", verdict="PROMOTE"):
    return dict(repo=repo, type="docs", next_move={"verdict": verdict})


def merge(pr, seconds, verdict=None, mode=None):
    return dict(repo="brain", pr=pr, issues=["org/brain#42"], merged_at=stamp(seconds),
                outcome="merged", policy_verdict=verdict, policy_mode=mode, written_at=stamp())


class Factory:
    def __init__(self, home, config):
        self.folder = home / ".claude/factory"
        self.folder.mkdir(parents=True)
        self.index = dict(ts=stamp(), stop="off", runs=dict(status="ok", items=[]),
                          events=dict(escalations=[], parks=[]), sweep=dict(status="ok", last_ok=stamp()))
        self.config = config
        metrics = home / "metrics.py"
        metrics.touch()
        config.update(factory_home=str(home), factory_metrics=str(metrics))
        self.metrics = (sys.executable, str(metrics), "lanes", "--json")
        self.spend = ("fake-spend", "--days", "1", "--json")
        self.replies = {self.metrics: {"lanes": [lane()]}, self.spend: {"totals": {"total": 497.69}}}
        self.calls = []
        self.state = Path(obsidian_utils._SECURE_DIR) / "factory-digest-state.json"
        self.events = []

    def snapshot(self):
        (self.folder / "index.json").write_text(json.dumps(self.index))

    def runs(self, *rows):
        (self.folder / "runs.jsonl").write_text("".join(
            (r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))

    def runner(self, argv, **kwargs):
        assert isinstance(argv, list)
        assert kwargs == dict(stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.calls.append(tuple(argv))
        answer = self.replies[tuple(argv)]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return subprocess.CompletedProcess(argv, answer, "")
        stdout = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(argv, 0, stdout)

    def render(self):
        return digest.render_section(now=NOW, runner=self.runner)

    def cli(self, command, *args, now=None):
        return digest.main([command, "--now", now or stamp(), *args], runner=self.runner)


@pytest.fixture
def factory(tmp_path, mock_config, monkeypatch):
    f = Factory(tmp_path, mock_config)
    monkeypatch.setattr(obsidian_utils, "append_event_log", lambda *args: f.events.append(args))
    return f


def test_buckets(factory):
    states = "working quiet at-gate stalled looping ended-turn dead limit unknown surprise".split()
    items = [dict(repo=s, state=s, session_id="1234567890") for s in states]
    items[0].update(issues=[1, 2], phase="4")
    items[2].update(issues=[356], phase="6c")
    factory.index.update(stop="on", runs=dict(status="ok", items=items),
                         events=dict(escalations=[dict(repo="a", state="dead", reason="no-session")],
                                     parks=[dict(repo="b", reason="review")]))
    factory.snapshot()
    section = factory.render()
    assert section.startswith("## Factory\n\n_As of 2026-12-03 02:01 UTC._")
    assert "- **Merged:** unknown (no runs.jsonl)" in section
    assert "- **Running:** 2\n  - working #1, #2, phase 4\n  - quiet 12345678\n" in section
    assert "- **Stalled:** 7\n" + "".join(f"  - {s} 12345678, {s}\n" for s in states[3:]) in section
    assert ("- **Waiting on you:** 4\n  - at-gate #356, at-gate, phase 6c\n"
            "  - escalation: a dead (no-session)\n  - park: b review\n  - STOP is on") in section


def test_merges(factory, capsys):
    factory.runs(merge(1, -60, "ALLOW", "act"), "{broken",
                 dict(merge(1, -60), written_at=stamp(-100)), merge(2, -59, "HOLD", "act"),
                 merge(3, -58, "ALLOW", "shadow"), merge(4, -57), merge(5, -61), merge(6, -10),
                 dict(merge(7, -20), outcome="no-merge"), dict(merge(8, -20), merged_at="bad"),
                 dict(merge(1, -25), repo="other"))
    assert factory.cli("render", "--since", "2026-12-03T02:00", "--until", stamp(-10)) == 0
    section = capsys.readouterr().out
    assert "- **Merged** since 2026-12-03 02:00 UTC: 5 (1 by policy, 4 by you)" in section
    for repo, pr, who in [("brain", 1, "policy"), ("other", 1, "you"),
                          *(("brain", n, "you") for n in (2, 3, 4))]:
        assert f"  - {repo} #{pr} (org/brain#42), by {who}" in section


def test_render_local_date_window(factory, monkeypatch, capsys):
    factory.runs(dict(merge(1, 0), merged_at="2026-12-01T06:59:00Z"),
                 dict(merge(2, 0), merged_at="2026-12-02T06:59:00Z"),
                 dict(merge(3, 0), merged_at="2026-12-02T07:00:00Z"))
    try:
        with monkeypatch.context() as scoped:
            scoped.setenv("TZ", "America/Denver")
            time.tzset()
            assert factory.cli("render", "--since-date", "2026-12-01", "--until-date", "2026-12-01") == 0
    finally:
        time.tzset()
    section = capsys.readouterr().out
    assert "- **Merged** since 2026-12-01 07:00 UTC: 1 (0 by policy, 1 by you)" in section
    assert "brain #2" in section
    assert "brain #1" not in section and "brain #3" not in section


def test_bad_since_date(factory, capsys):
    assert factory.cli("render", "--since-date", "2026-13-01") == 2
    assert "--since-date" in capsys.readouterr().err


@pytest.mark.parametrize("source", [None, "{", "[]", "invalid ts", -361, 61, "runs error"])
def test_untrusted_index(factory, source):
    factory.runs()
    factory.index["runs"]["items"] = [dict(repo="hidden", state="working")]
    if isinstance(source, int) or source in ("invalid ts", "runs error"):
        factory.index["ts"] = stamp(source) if isinstance(source, int) else stamp()
        if source == "runs error":
            factory.index["runs"]["status"] = "error"
        elif source == "invalid ts":
            factory.index["ts"] = None
        factory.snapshot()
    elif source is not None:
        (factory.folder / "index.json").write_text(source)
    section = factory.render()
    if source != "runs error":
        assert "- index stale" in section
    for bucket in ("Running", "Stalled", "Waiting on you"):
        assert f"- **{bucket}:** unknown" in section
    assert "hidden" not in section


@pytest.mark.parametrize("sweep_age,lane_age,expected", [
    (10800, None, None), (10801, None, "3h 0m"), (0, 41, "41s"),
    (0, 720, "12m"), (10801, 10920, "3h 2m"), (187200, 720, "2d 4h")])
def test_metrics_age(factory, sweep_age, lane_age, expected):
    factory.index["sweep"]["last_ok"] = stamp(-sweep_age)
    factory.snapshot()
    factory.replies[factory.metrics].update(stale=lane_age is not None, age_s=lane_age)
    lines = [s for s in factory.render().splitlines() if s.startswith("- metrics")]
    assert lines == ([f"- metrics stale {expected}"] if expected else [])


@pytest.mark.parametrize("sweep", [dict(status="error", last_ok=stamp()), dict(status="ok")])
def test_metrics_unknown(factory, sweep):
    factory.index["sweep"] = sweep
    factory.snapshot()
    assert "- metrics unknown" in factory.render()


def test_lane_diff_and_read_only_render(factory, capsys, tmp_path):
    factory.snapshot()
    state = tmp_path / "alternate.json"
    assert factory.cli("render", "--state", str(state)) == 0
    assert "- **Lane verdicts:** first digest, 1 lanes recorded" in capsys.readouterr().out
    assert not state.exists() and not factory.state.exists()
    previous = json.dumps({"verdicts": {"brain/docs": "WAIT", "gone/docs": "SKIP"}})
    state.write_text(previous)
    factory.replies[factory.metrics]["lanes"].append(lane("new"))
    assert factory.cli("render", "--state", str(state)) == 0
    changed = capsys.readouterr().out
    assert "- **Lane verdicts changed:** 2" in changed
    assert "  - brain/docs: WAIT → PROMOTE" in changed
    assert "  - new/docs: (new) → PROMOTE" in changed
    assert "gone" not in changed
    assert state.read_text() == previous
    factory.state.write_text(json.dumps({"verdicts": {"brain/docs": "PROMOTE", "new/docs": "PROMOTE"}}))
    assert "- **Lane verdicts changed:** 0" in factory.render()


@pytest.mark.parametrize("have_runs", [True, False])
def test_first_write_with_failed_lanes(factory, monkeypatch, have_runs):
    factory.snapshot()
    if have_runs:
        factory.runs()
    monkeypatch.setattr(obsidian_utils, "write_vault_note", lambda *args: None)
    factory.replies[factory.metrics] = 1
    assert factory.cli("write") == 0
    expected = {"v": 1, "ts": stamp()} if have_runs else {"v": 1}
    assert json.loads(factory.state.read_text()) == expected

    factory.replies[factory.metrics] = {"lanes": [lane()]}
    assert "- **Lane verdicts:** first digest, 1 lanes recorded" in factory.render().splitlines()


def test_non_dict_verdicts(factory):
    factory.snapshot()
    factory.state.write_text(json.dumps({"verdicts": []}))
    assert "- **Lane verdicts:** first digest, 1 lanes recorded" in factory.render().splitlines()


@pytest.mark.parametrize("command", ["metrics", "spend"])
@pytest.mark.parametrize("response,reason", [(subprocess.TimeoutExpired("fake", 60), "timeout"),
    (1, "exit-1"), ("{", "bad-output"), (OSError(), "error"), ({"totals": {"total": True}}, "bad-output")])
def test_command_failure(factory, command, response, reason):
    factory.snapshot()
    factory.config["factory_spend_cmd"] = ["fake-spend"]
    factory.replies[getattr(factory, command)] = response
    label = "Spend" if command == "spend" else "Lane verdicts"
    assert f"- **{label}:** unknown ({command}-{reason})" in factory.render()


@pytest.mark.parametrize("path,reason", [("metrics.py", "metrics-path-not-absolute"),
                                        ("~/missing.py", "no-metrics")])
def test_metrics_path(factory, path, reason):
    factory.snapshot()
    factory.config["factory_metrics"] = path
    assert f"- **Lane verdicts:** unknown ({reason})" in factory.render()
    assert factory.calls == []


def test_spend(factory):
    factory.snapshot()
    assert "- **Spend:** unknown (factory_spend_cmd not set)" in factory.render()
    factory.config.update(factory_spend_cmd=["fake-spend"])
    factory.replies[factory.spend] = dict(days=[], totals=dict(total=497.69))
    assert "- **Spend:** $497.69 yesterday" in factory.render().splitlines()
    factory.config["factory_spend_baseline"] = 289.69
    assert "- **Spend:** $497.69 yesterday vs baseline $289.69 a day (172%)" in factory.render()


def test_empty_home_override(factory, tmp_path, capsys):
    factory.snapshot()
    for command, expected in [("render", ""), ("write", "no factory data\n")]:
        assert factory.cli(command, "--home", str(tmp_path / "empty")) == 0
        assert capsys.readouterr().out == expected
    assert factory.calls == []
    assert not factory.state.exists()


def test_write_then_write_again(factory, monkeypatch, capsys):
    factory.snapshot()
    factory.runs(merge(1, -30), merge(2, 30))
    notes = []
    vault_writer = obsidian_utils.write_vault_note

    def write_note(vault, folder, filename, content):
        assert vault == factory.config["vault_path"] and folder == factory.config["insights_folder"]
        assert factory.state.exists() == bool(notes)
        def check_private(path, mode):
            # The vault writer requests the same mode mkstemp already supplied.
            assert stat.S_IMODE(os.stat(path).st_mode) == mode == 0o600
        with monkeypatch.context() as scoped:
            scoped.setattr(os, "chmod", check_private)
            error = vault_writer(vault, folder, filename, content)
        notes.append(Path(vault) / folder / filename)
        return error

    monkeypatch.setattr(obsidian_utils, "write_vault_note", write_note)
    assert factory.cli("write") == 0
    assert capsys.readouterr().out == f"OK: {notes[0]}\n"
    assert notes[0].name == "2026-12-03-factory-digest-0201.md"
    assert notes[0].read_text().startswith("---\ntype: claude-standup\ndate: 2026-12-03\n"
        "tags: [claude/standup, claude/auto, claude/topic/factory]\n---\n\n"
        "# Factory digest 2026-12-03 02:01 UTC\n\n## Factory\n")
    assert "- **Merged** since 2026-12-02 02:01 UTC: 1" in notes[0].read_text()
    for path in (notes[0], factory.state):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    verdicts = {"brain/docs": "PROMOTE"}
    assert json.loads(factory.state.read_text()) == dict(v=1, ts=stamp(), verdicts=verdicts)
    factory.replies[factory.metrics] = 1
    assert factory.cli("write", now=stamp(60)) == 0
    second = notes[1].read_text()
    assert "- **Merged** since 2026-12-03 02:01 UTC: 1" in second
    assert "brain #2" in second and "brain #1" not in second
    assert json.loads(factory.state.read_text()) == dict(v=1, ts=stamp(60), verdicts=verdicts)
    assert [name for name, fields in factory.events if fields] == ["FactoryDigest"] * 2


@pytest.mark.parametrize("runs_status", ["missing", "unreadable"])
def test_write_keeps_merge_window_when_runs_unavailable(factory, monkeypatch, runs_status):
    factory.snapshot()
    runs_path = factory.folder / "runs.jsonl"
    if runs_status == "unreadable":
        runs_path.mkdir()
    previous_ts = stamp(-120)
    factory.state.write_text(json.dumps({"v": 1, "ts": previous_ts,
                                         "verdicts": {"brain/docs": "WAIT"}}))
    notes = []
    monkeypatch.setattr(obsidian_utils, "write_vault_note",
                        lambda vault, folder, filename, content: notes.append(content))

    assert factory.cli("write") == 0
    reason = "no" if runs_status == "missing" else "unreadable"
    assert f"- **Merged:** unknown ({reason} runs.jsonl)" in notes[0]
    verdicts = {"brain/docs": "PROMOTE"}
    assert json.loads(factory.state.read_text()) == dict(v=1, ts=previous_ts, verdicts=verdicts)

    if runs_status == "unreadable":
        runs_path.rmdir()
    factory.runs(merge(1, -60))
    assert factory.cli("write", now=stamp(60)) == 0
    assert "- **Merged** since 2026-12-03 01:59 UTC: 1" in notes[1]
    assert "brain #1" in notes[1]
    assert json.loads(factory.state.read_text()) == dict(v=1, ts=stamp(60), verdicts=verdicts)


@pytest.mark.parametrize("reason", ["disk full", "vault_path"])
def test_write_failure(factory, monkeypatch, capsys, reason):
    factory.snapshot()
    factory.state.write_text('{"v":1}')
    if reason == "vault_path":
        del factory.config["vault_path"]
    monkeypatch.setattr(obsidian_utils, "write_vault_note", lambda *args: "disk full")
    assert factory.cli("write") == 1
    err = capsys.readouterr().err
    assert "ERROR:" in err and reason in err
    assert factory.state.read_text() == '{"v":1}'


@pytest.mark.parametrize("flag", ["--now", "--since", "--until"])
def test_bad_timestamp(factory, capsys, flag):
    assert factory.cli("render", flag, "not-a-date") == 2
    assert flag in capsys.readouterr().err


def test_render_exception(factory, monkeypatch, capsys):
    def broken():
        raise RuntimeError("sensitive detail")
    monkeypatch.setattr(obsidian_utils, "load_config", broken)
    expected = "## Factory\n\n- factory digest unavailable (RuntimeError)\n"
    assert factory.render() == expected
    assert factory.cli("render") == 0
    assert capsys.readouterr().out == expected


@pytest.mark.parametrize("have_state", [True, False])
def test_write_render_exception_preserves_state(factory, monkeypatch, have_state):
    original = b'{ "v": 1, "ts": "2026-12-02T02:01:00Z" }\n'
    if have_state:
        factory.state.write_bytes(original)
    notes = []

    def broken(*args):
        raise RuntimeError("sensitive detail")

    monkeypatch.setattr(digest, "_render", broken)
    monkeypatch.setattr(obsidian_utils, "write_vault_note",
                        lambda vault, folder, filename, content: notes.append(content))
    assert factory.cli("write") == 0
    assert len(notes) == 1
    assert notes[0].endswith("## Factory\n\n- factory digest unavailable (RuntimeError)\n")
    if have_state:
        assert factory.state.read_bytes() == original
    else:
        assert not factory.state.exists()


def test_atomic_state_replace_failure(factory, tmp_path, monkeypatch, capsys):
    factory.snapshot()
    factory.runs()
    path = tmp_path / "private" / "state.json"
    monkeypatch.setattr(obsidian_utils, "write_vault_note", lambda *args: None)
    assert factory.cli("write", "--state", str(path)) == 0
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    original = path.read_bytes()

    def fail_replace(source, destination):
        assert Path(source).parent == path.parent
        assert Path(destination) == path
        assert json.loads(Path(source).read_text())["ts"] == stamp(60)
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    assert factory.cli("write", "--state", str(path), now=stamp(60)) == 1
    assert "ERROR: replace failed" in capsys.readouterr().err
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("offset", [-360, 60])
def test_fresh_boundary_and_zero_counts(factory, offset):
    factory.index["ts"] = stamp(offset)
    factory.snapshot()
    factory.runs()
    section = factory.render()
    assert "- **Merged** since 2026-12-02 02:01 UTC: 0" in section.splitlines()
    for bucket in ("Running", "Stalled", "Waiting on you"):
        assert f"- **{bucket}:** 0" in section.splitlines()


def test_default_home_and_metrics_are_resolved_at_call_time(factory, monkeypatch):
    home = factory.folder.parent.parent
    monkeypatch.setenv("HOME", str(home))
    del factory.config["factory_home"]
    del factory.config["factory_metrics"]
    metrics = factory.folder / "metrics/scripts/factory-metrics.py"
    metrics.parent.mkdir(parents=True)
    metrics.touch()
    argv = (sys.executable, str(metrics), "lanes", "--json")
    factory.replies[argv] = {"lanes": []}
    factory.snapshot()
    assert "- **Lane verdicts:** first digest, 0 lanes recorded" in factory.render()
    assert factory.calls == [argv]
