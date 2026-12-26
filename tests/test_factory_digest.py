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


def after_sweep(last_ok):
    """The saved start after a sweep `last_ok` seconds after NOW: just past what it recorded."""
    start = NOW + timedelta(seconds=last_ok - 3600, microseconds=1)
    return start.isoformat().replace("+00:00", "Z")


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

    def sweep(self, last_ok, ts=None):
        """Save an index whose last good sweep ended `last_ok` seconds after NOW."""
        self.index.update(ts=stamp(last_ok if ts is None else ts),
                          sweep=dict(status="ok", last_ok=stamp(last_ok)))
        self.snapshot()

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
    factory.snapshot()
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
    factory.snapshot()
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


@pytest.mark.parametrize("sweep", [dict(status="error", last_ok=stamp()), dict(status="ok"),
                                   dict(status="ok", last_ok=stamp(61))])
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
    # Known up to 60 minutes before the sweep; otherwise the start this digest used.
    expected = {"v": 1, "ts": after_sweep(0) if have_runs else stamp(-86400)}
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
    factory.runs(merge(1, -3601), merge(2, 30))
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
    assert json.loads(factory.state.read_text()) == dict(v=1, ts=after_sweep(0), verdicts=verdicts)
    factory.replies[factory.metrics] = 1
    factory.sweep(7200)
    assert factory.cli("write", now=stamp(7200)) == 0
    second = notes[1].read_text()
    assert "- **Merged** since 2026-12-03 01:01 UTC: 1" in second
    assert "brain #2" in second and "brain #1" not in second
    assert json.loads(factory.state.read_text()) == dict(v=1, ts=after_sweep(7200), verdicts=verdicts)
    assert [name for name, fields in factory.events if fields] == ["FactoryDigest"] * 2


@pytest.mark.parametrize("runs_status", ["missing", "unreadable"])
def test_write_keeps_merge_window_when_runs_unavailable(factory, monkeypatch, runs_status):
    factory.snapshot()
    runs_path = factory.folder / "runs.jsonl"
    if runs_status == "unreadable":
        runs_path.mkdir()
    previous_ts = stamp(-7200)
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
    factory.sweep(7200)
    assert factory.cli("write", now=stamp(7200)) == 0
    assert "- **Merged** since 2026-12-03 00:01 UTC: 1" in notes[1]
    assert "brain #1" in notes[1]
    assert json.loads(factory.state.read_text()) == dict(v=1, ts=after_sweep(7200), verdicts=verdicts)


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
        assert json.loads(Path(source).read_text())["ts"] == after_sweep(7200)
        raise OSError("replace failed")

    factory.sweep(7200)
    monkeypatch.setattr(os, "replace", fail_replace)
    assert factory.cli("write", "--state", str(path), now=stamp(7200)) == 1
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


AGE = 21 * 3600 + 46 * 60
SINCE = "- **Merged** since 2026-12-02 02:01 UTC: "


def merged_lines(section):
    lines = section.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("- **Merged"))
    end = next(i for i in range(start + 1, len(lines)) if not lines[i].startswith("  - "))
    return lines[start:end]


@pytest.mark.parametrize("rows,expected", [
    ((), [SINCE + "unknown (last good sweep 21h 46m ago)"]),
    ((merge(1, -80000, "ALLOW", "act"), merge(2, -79000)),
     [SINCE + "at least 2 (1 by policy, 1 by you), last good sweep 21h 46m ago",
      "  - brain #1 (org/brain#42), by policy", "  - brain #2 (org/brain#42), by you"])])
def test_stale_sweep_never_prints_a_full_count(factory, rows, expected):
    factory.sweep(-AGE, ts=0)
    factory.runs(*rows)
    section = factory.render()
    assert merged_lines(section) == expected
    assert "- metrics stale 21h 46m" in section


@pytest.mark.parametrize("age,known", [(-60, True), (-61, False), (0, True), (10800, True), (10801, False)])
@pytest.mark.parametrize("count", [0, 2])
def test_sweep_age_limits(factory, age, known, count):
    factory.sweep(-age, ts=0)
    factory.runs(*(merge(n, -20000 - n) for n in range(count)))
    header = merged_lines(factory.render())[0]
    if known:
        assert header == SINCE + ("2 (0 by policy, 2 by you)" if count else "0")
    else:
        assert header.startswith(SINCE + ("at least 2 (" if count else "unknown ("))


@pytest.mark.parametrize("minutes,known", [(60, True), (59, False)])
def test_stale_sweep_and_an_earlier_window(factory, capsys, minutes, known):
    factory.sweep(-AGE, ts=0)
    factory.runs()
    until = stamp(-AGE - 60 * minutes)
    assert factory.cli("render", "--since", stamp(-172800), "--until", until) == 0
    header = merged_lines(capsys.readouterr().out)[0]
    assert header == ("- **Merged** since 2026-12-01 02:01 UTC: "
                      + ("0" if known else "unknown (last good sweep 21h 46m ago)"))


@pytest.mark.parametrize("index", [
    None, "{", "[]", {}, {"sweep": None}, {"sweep": []}, {"sweep": "ok"},
    {"sweep": {"status": "ok"}}, {"sweep": {"status": "ok", "last_ok": 5}},
    {"sweep": {"status": "ok", "last_ok": "yesterday"}},
    {"sweep": {"status": "unknown", "last_ok": stamp()}},
    {"sweep": {"status": "ok", "last_ok": "0001-01-01T00:00:00Z"}}])
@pytest.mark.parametrize("count", [0, 2])
def test_no_usable_sweep_time(factory, index, count):
    if isinstance(index, dict):
        index = json.dumps(dict(ts=stamp(), **index))
    if index is not None:
        (factory.folder / "index.json").write_text(index)
    factory.runs(*(merge(n, -20000 - n) for n in range(count)))
    lines = merged_lines(factory.render())
    assert lines[0] == SINCE + ("at least 2 (0 by policy, 2 by you), no good sweep time" if count
                                else "unknown (no good sweep time)")
    assert len(lines) == 1 + count


@pytest.mark.parametrize("ts,warning", [
    (stamp(-3600), "- index stale 1h 0m"), (None, "- index stale: invalid ts"),
    (stamp(61), "- index stale: 1m in the future")])
def test_old_index_still_dates_the_sweep(factory, ts, warning):
    factory.sweep(-3600)
    factory.index["ts"] = ts
    factory.snapshot()
    factory.runs()
    section = factory.render()
    assert warning in section.splitlines()
    assert merged_lines(section) == [SINCE + "0"]


@pytest.fixture
def notes(monkeypatch):
    written = []
    monkeypatch.setattr(obsidian_utils, "write_vault_note",
                        lambda vault, folder, filename, content: written.append(content))
    return written


def saved_start(factory):
    return json.loads(factory.state.read_text())["ts"]


# Saved start, last good sweep, a merge recorded before the outage and one recorded only after it,
# in seconds from NOW. With a saved start, both merges are older than the 24-hour default window.
@pytest.mark.parametrize("have_state,start,outage,early,late", [
    (True, -259200, -216000, -230000, -200000), (False, -86400, -AGE, -80000, -30000)])
@pytest.mark.parametrize("has_early", [False, True])
def test_digest_after_an_outage_covers_the_gap(factory, notes, have_state, start, outage, early,
                                               late, has_early):
    if have_state:
        factory.state.write_text(json.dumps({"v": 1, "ts": stamp(start)}))
    factory.sweep(outage, ts=0)
    rows = [merge(2, early)] if has_early else []
    factory.runs(*rows)
    assert factory.cli("write") == 0
    header = merged_lines(notes[0])[0].partition(": ")[2]
    assert header.startswith("at least 1 (" if has_early else "unknown (")
    assert saved_start(factory) == stamp(start)

    factory.runs(*rows, merge(1, late))
    factory.sweep(43200)
    assert factory.cli("write", now=stamp(43200)) == 0
    header = merged_lines(notes[1])[0].partition(": ")[2]
    assert header.startswith(f"{1 + len(rows)} (")
    assert "brain #1 " in notes[1]
    assert saved_start(factory) == after_sweep(43200)


def test_merge_held_back_on_a_normal_day_is_listed_once(factory, notes):
    factory.sweep(-1800, ts=0)
    factory.runs()
    assert factory.cli("write") == 0
    assert saved_start(factory) == after_sweep(-1800)
    factory.runs(merge(1, -2400))
    for n in (1, 2):
        factory.sweep(43200 * n)
        assert factory.cli("write", now=stamp(43200 * n)) == 0
    assert ["brain #1 " in note for note in notes] == [False, True, False]


def test_merge_at_the_recorded_boundary_is_listed_once(factory, notes):
    factory.sweep(0)
    factory.runs(merge(1, -3600))
    assert factory.cli("write") == 0
    factory.sweep(43200)
    assert factory.cli("write", now=stamp(43200)) == 0
    assert ["brain #1 " in note for note in notes] == [True, False]


def test_index_is_read_before_runs(factory, notes, monkeypatch):
    """A sweep that ends between the two reads must not move the start past its merges."""
    factory.sweep(-7200, ts=0)
    factory.runs()
    read_index = digest._read_index

    def sweep_ends_after_the_index_read(path, now):
        result = read_index(path, now)
        with (factory.folder / "runs.jsonl").open("a") as handle:
            handle.write(json.dumps(merge(1, -5000)) + "\n")
        factory.sweep(0)
        return result

    monkeypatch.setattr(digest, "_read_index", sweep_ends_after_the_index_read)
    assert factory.cli("write") == 0
    assert "brain #1 " in notes[0]
    assert saved_start(factory) == after_sweep(-7200)


@pytest.mark.parametrize("saved,expected", [(-600, stamp(-600)), (-7200, after_sweep(0)),
                                            (60, after_sweep(0))])
def test_saved_start_only_moves_forward(factory, notes, saved, expected):
    """A saved start after now is not usable, so it falls back to the last day."""
    factory.state.write_text(json.dumps({"v": 1, "ts": stamp(saved)}))
    factory.sweep(0)
    factory.runs()
    assert factory.cli("write") == 0
    assert saved_start(factory) == expected
    assert (SINCE in notes[0]) == (saved > 0)
