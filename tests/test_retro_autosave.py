"""Decision, persistence, and CLI contracts for /retro --ship."""

from datetime import datetime
import json
from pathlib import Path
import stat
import subprocess
import sys
from unittest.mock import Mock

import pytest

import retro_autosave as retro


NOW = datetime.fromisoformat("2027-01-15T01:30:00-08:00")
ON = b'{ "auto": true }\n'


def counts(n, stamps, rate=None):
    return json.dumps({"gates": {"save": {"n": n, "stamps": stamps, "rate": rate}}})


def script(tmp_path, stdout, code=0):
    path = tmp_path / "metrics.py"
    path.write_text(f"print({stdout!r})\nraise SystemExit({code})\n")
    return path


@pytest.fixture(autouse=True)
def events(monkeypatch):
    log = Mock()
    monkeypatch.setattr(retro.obsidian_utils, "append_event_log", log)
    return log


@pytest.mark.parametrize("n, stamps, prior, mode, reason", [
    (100, 95, None, "auto", "rate-high"),
    (100, 100, None, "auto", "rate-high"),
    (100, 94, None, "ask", "hold-ask"),
    (100, 94, ON, "auto", "hold-auto"),
    (100, 90, ON, "auto", "hold-auto"),
    (100, 90, b'{"auto":false}', "ask", "hold-ask"),
    (100, 89, ON, "ask", "rate-low"),
    (99, 99, ON, "ask", "too-few"),
    (0, 0, ON, "ask", "too-few"),
    (10000, 9496, None, "ask", "hold-ask"),
])
def test_thresholds(tmp_path, events, n, stamps, prior, mode, reason):
    path = script(tmp_path, counts(n, stamps, 0.95 if n == 10000 else None))
    state = tmp_path / "state"
    if prior is not None:
        state.write_bytes(prior)
    result = retro.decide(path, state, NOW)
    assert result == dict(mode=mode, reason=reason, n=n, stamps=stamps)
    events.assert_called_once_with("RetroAutosave", result)
    if reason.startswith("hold"):
        assert (state.read_bytes() if state.exists() else None) == prior
    else:
        assert json.loads(state.read_bytes()) == dict(
            v=1, auto=mode == "auto", ts=NOW.isoformat(), n=n, stamps=stamps,
        )


@pytest.mark.parametrize("output, code, reason", [
    (None, 0, "no-metrics"),
    (counts(100, 100), 2, "metrics-exit-2"),
    ("garbage", 0, "metrics-bad-output"),
    ("[]", 0, "metrics-bad-output"),
    ("{}", 0, "metrics-bad-output"),
    ('{"gates":[]}', 0, "metrics-bad-output"),
    ('{"gates":{}}', 0, "metrics-bad-output"),
    ('{"gates":{"save":[]}}', 0, "metrics-bad-output"),
    ('{"gates":{"save":{"n":100}}}', 0, "metrics-bad-output"),
    *[(counts(n, s), 0, "metrics-bad-output") for n, s in [
        (True, 1), ("100", 95), (100.0, 95), (-1, 0), (100, -1),
        (100, 101), (100, False), (100, "95"), (100, 95.0),
    ]],
])
def test_bad_metrics_preserve_latch(tmp_path, events, output, code, reason):
    state = tmp_path / "state"
    state.write_bytes(ON)
    path = tmp_path / "missing" if output is None else script(tmp_path, output, code)
    result = retro.decide(path, state, NOW)
    assert result == dict(mode="ask", reason=reason, n=None, stamps=None)
    assert state.read_bytes() == ON
    events.assert_called_once_with("RetroAutosave", result)


@pytest.mark.parametrize("error, reason", [
    (subprocess.TimeoutExpired("metrics", 15), "metrics-timeout"),
    (OSError("spawn failed"), "metrics-error"),
])
def test_runner_failure(tmp_path, events, error, reason):
    state = tmp_path / "state"
    state.write_bytes(ON)
    result = retro.decide(script(tmp_path, ""), state, NOW, Mock(side_effect=error))
    assert result == dict(mode="ask", reason=reason, n=None, stamps=None)
    assert state.read_bytes() == ON
    events.assert_called_once_with("RetroAutosave", result)


@pytest.mark.parametrize("now, since", [
    (NOW, "2026-11-16"),
    (datetime.fromisoformat("2026-12-31T20:00:00-08:00"), "2026-11-02"),
])
def test_runner_contract(tmp_path, now, since):
    path = script(tmp_path, "")
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, counts(100, 94)))
    retro.decide(path, tmp_path / "state", now, runner)
    runner.assert_called_once_with(
        [sys.executable, str(path), "retro-gates", "--since", since, "--json"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )


def test_relative_cli_path_is_never_run(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "foo.py").write_text("open('ran', 'w').close()")
    assert retro.main(["decide", "--metrics", "foo.py"]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "metrics-path-not-absolute"
    assert not (tmp_path / "ran").exists()


def test_config_and_cli_output(tmp_path, monkeypatch, capsys, events):
    monkeypatch.setenv("HOME", str(tmp_path))
    script(tmp_path, counts(100, 95))
    monkeypatch.setattr(retro.obsidian_utils, "load_config",
                        lambda: {"retro_autosave_metrics": "~/metrics.py"})
    assert retro.main(["decide", "--now", NOW.isoformat()]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    result = json.loads(lines[0])
    assert result == dict(mode="auto", reason="rate-high", n=100, stamps=95)
    events.assert_called_once_with("RetroAutosave", result)
    assert (Path(retro.obsidian_utils._SECURE_DIR) / retro.STATE_NAME).is_file()


@pytest.mark.parametrize("config", [{}, {"retro_autosave_metrics": ""},
                                    {"retro_autosave_metrics": 1}, RuntimeError()])
def test_default_expands_at_call_time(tmp_path, monkeypatch, config):
    monkeypatch.setenv("HOME", str(tmp_path))
    loader = Mock(side_effect=config) if isinstance(config, Exception) else Mock(return_value=config)
    monkeypatch.setattr(retro.obsidian_utils, "load_config", loader)
    state = tmp_path / "state"
    assert retro.decide(None, state, NOW)["reason"] == "no-metrics"
    path = tmp_path / ".claude/factory/metrics/scripts/factory-metrics.py"
    path.parent.mkdir(parents=True)
    script(tmp_path, counts(100, 95)).rename(path)
    assert retro.decide(None, state, NOW)["reason"] == "rate-high"


@pytest.mark.parametrize("prior", [b"corrupt", b"[]", b'{"auto":1}', b"\xff"])
def test_invalid_latch_holds_ask(tmp_path, prior):
    state = tmp_path / "state"
    state.write_bytes(prior)
    assert retro.decide(script(tmp_path, counts(100, 94)), state, NOW)["reason"] == "hold-ask"
    assert state.read_bytes() == prior


def test_private_latch_and_replace_failure(tmp_path, monkeypatch):
    state = tmp_path / "private" / "state"
    retro.decide(script(tmp_path, counts(100, 89)), state, NOW)
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert stat.S_IMODE(state.parent.stat().st_mode) == 0o700
    assert list(state.parent.iterdir()) == [state]
    before = state.read_bytes()
    monkeypatch.setattr(retro.os, "replace", Mock(side_effect=OSError("replace failed")))
    assert retro.decide(script(tmp_path, counts(100, 95)), state, NOW)["mode"] == "auto"
    assert state.read_bytes() == before
    assert list(state.parent.iterdir()) == [state]


def test_naive_now_usage_error(capsys, events):
    with pytest.raises(SystemExit) as exc:
        retro.main(["decide", "--now", "2026-12-02T10:00:00"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "timezone" in captured.err
    events.assert_not_called()


def test_unexpected_cli_error(monkeypatch, capsys, events):
    monkeypatch.setattr(retro, "decide", Mock(side_effect=RuntimeError()))
    events.side_effect = OSError("log unavailable")
    assert retro.main(["decide"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    result = json.loads(lines[0])
    assert result == dict(mode="ask", reason="error", n=None, stamps=None)
    events.assert_called_once_with("RetroAutosave", result)
