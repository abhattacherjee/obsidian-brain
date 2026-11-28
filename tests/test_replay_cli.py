"""Subprocess + in-process tests for scripts/dev-test/replay-sessionend.py (#124).

Test isolation strategy (3 layers):
1. HOME redirection — every test sets HOME=tmp_path; the replay CLI's hook log,
   config, and projects/ all resolve under tmp_path via os.path.expanduser.
2. _REAL_VAULT_GUARD env sentinel — replay CLI refuses to run if the resolved
   vault path is under ~/obsidian/. Catches the case where HOME redirection
   silently fails.
3. --dry-run — patches write_vault_note to record (path, len) tuples instead
   of writing. Used in --mode reaper tests where reaper would otherwise
   produce notes.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_REPLAY_SCRIPT = _REPO_ROOT / "scripts" / "dev-test" / "replay-sessionend.py"
_FIXTURES = _REPO_ROOT / "tests" / "fixtures" / "sessionend-replay"
_CWD = "/workspace/obsidian-brain"

# Import the script as a module (filename has hyphens).
_spec = importlib.util.spec_from_file_location("replay_sessionend", _REPLAY_SCRIPT)
replay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(replay)  # type: ignore[union-attr]


# One path separator: "/", JSON-escaped "\\/", backslashes (single or escaped), or "%2F".
_SEP = r"(?:\\*/|\\+|%2[Ff]|%5[Cc])"
_HOME_PATH_RE = re.compile(
    rf"(?:[A-Za-z](?::|%3[Aa]))?{_SEP}(?:users|home){_SEP}(?:%40|[\w.@-])+|-(?:users|home)-[\w.@]+",
    re.IGNORECASE,
)


def _home_path_hits(text: str) -> list[str]:
    """Home-directory paths in raw text: POSIX, Windows, JSON-escaped, URL-encoded, slugs."""
    hits = _HOME_PATH_RE.findall(text)
    # Also scan the percent-decoded text (catches "%2FUsers%2F%61lice"). A decoded hit
    # that is just the decoded form of a raw hit is the same path, so skip it.
    seen = {urllib.parse.unquote(h) for h in hits} | set(hits)
    for hit in _HOME_PATH_RE.findall(urllib.parse.unquote(text)):
        if hit not in seen:
            seen.add(hit)
            hits.append(hit)
    return hits


def _json_strings(value):
    """Yield every string in a decoded JSON value (dict keys and values, lists)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _json_strings(k)
            yield from _json_strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _json_strings(v)


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Redirect $HOME to tmp_path with synthetic obsidian-brain config + vault."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("_REAL_VAULT_GUARD", "1")
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    config = {
        "vault_path": str(tmp_path / "vault"),
        "sessions_folder": "sessions",
        "insights_folder": "insights",
        "dashboards_folder": "dashboards",
        "min_messages": 3,
        "min_duration_minutes": 2,
        "summary_model": "haiku",
        "auto_log_enabled": True,
        "snapshot_on_compact": True,
        "snapshot_on_clear": True,
    }
    (claude_dir / "obsidian-brain-config.json").write_text(json.dumps(config))
    (tmp_path / "vault" / "sessions").mkdir(parents=True)
    (tmp_path / "vault" / "insights").mkdir(parents=True)
    return tmp_path


def _run_cli(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run(
        [sys.executable, str(_REPLAY_SCRIPT), *args],
        capture_output=True, text=True, env=env, cwd=str(_REPO_ROOT),
    )


# -------------------- TestReplayCliArgparse --------------------

class TestReplayCliArgparse:
    def test_missing_jsonl(self):
        result = _run_cli("--cwd", "/fake")
        assert result.returncode == 2
        assert "--jsonl" in result.stderr

    def test_invalid_mode(self):
        result = _run_cli(
            "--jsonl", str(_FIXTURES / "short-session-14msg-truncated.jsonl"),
            "--cwd", "/fake",
            "--mode", "bogus",
        )
        assert result.returncode == 2
        assert "invalid choice" in result.stderr.lower() or "bogus" in result.stderr

    def test_help_renders(self):
        result = _run_cli("--help")
        assert result.returncode == 0
        assert "--jsonl" in result.stdout
        assert "--mode" in result.stdout

    def test_dry_run_does_not_touch_disk(self, isolated_home):
        result = _run_cli(
            "--jsonl", str(_FIXTURES / "short-session-14msg-truncated.jsonl"),
            "--cwd", _CWD,
            "--dry-run",
            "--json",
            env_extra={"HOME": str(isolated_home), "_REAL_VAULT_GUARD": "1"},
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        out = json.loads(result.stdout)
        # vault_writes is a list (possibly empty); no real session note files.
        assert isinstance(out["vault_writes"], list)
        sessions_dir = isolated_home / "vault" / "sessions"
        assert not list(sessions_dir.glob("*.md"))

    def test_jsonl_path_does_not_exist(self, isolated_home, tmp_path):
        """Guard at _run_sessionend line ~174: --jsonl provided but file missing."""
        result = _run_cli(
            "--jsonl", str(tmp_path / "nonexistent.jsonl"),
            "--cwd", _CWD,
            env_extra={"HOME": str(isolated_home), "_REAL_VAULT_GUARD": "1"},
        )
        assert result.returncode == 2
        assert "not found" in result.stderr.lower()


# -------------------- TestReplayCliCaptureAlgorithm --------------------

class TestReplayCliCaptureAlgorithm:
    """Exercise the truncation halving loop and NO_LOG_LINE_EMITTED sentinel."""

    def test_halving_loop_actually_executes(self, tmp_path):
        """Construct a fixture that requires at least one halving iteration."""
        # Import capture script as module.
        capture_path = _REPO_ROOT / "scripts" / "dev-test" / "capture-jsonl-fixture.py"
        spec = importlib.util.spec_from_file_location("capture_jsonl_fixture", capture_path)
        capture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(capture)  # type: ignore[union-attr]

        # 100 records × 4 KB body bypasses small-source passthrough (head+tail=60).
        # max_bytes=10240 forces several halvings: head/tail starts at 30 → 15 →
        # 7 → 3 → 1; iter 4 (1+marker+1 ≈ 9 KB) fits under 10 KB.
        src = tmp_path / "big.jsonl"
        out = tmp_path / "small.jsonl"
        records = []
        for i in range(100):
            records.append(json.dumps({
                "type": "user" if i % 2 == 0 else "assistant",
                "uuid": f"00000000-0000-0000-0000-{i:012d}",
                "timestamp": f"2026-05-01T00:{i % 60:02d}:00.000Z",
                "cwd": "/fake/cwd",
                "message": {"role": "user", "content": "x" * 4096},
            }))
        src.write_text("\n".join(records) + "\n")
        rc = capture.main(["--source", str(src), "--out", str(out), "--max-bytes", "10240"])
        assert rc == 0, "halving loop should converge"
        assert out.stat().st_size <= 10240
        # Verify halving actually happened: output has fewer than 30+30+1 records.
        lines = [json.loads(l) for l in out.read_text().splitlines() if l.strip()]
        assert len(lines) < 61, f"expected halved output (<61 records), got {len(lines)}"

    def test_no_log_line_emitted_sentinel(self, isolated_home):
        """If _run() returns without writing to the hook log, CLI emits the sentinel.

        Reproduce by passing a transcript_path that's parsed-but-empty: the cwd
        gets a slug, fixture is staged, _run() reads stdin, but if auto_log is
        OFF the hook's universal-emit guarantee from #123 should still emit
        a SKIPPED_AUTO_LOG_OFF line. This test is the negative — we use a config
        with auto_log OFF and assert outcome is SKIPPED_AUTO_LOG_OFF (not the
        NO_LOG_LINE_EMITTED sentinel) which proves the universal-emit invariant
        from #123 holds. If #123 ever regresses, this test will flip to
        NO_LOG_LINE_EMITTED and surface the regression loudly.
        """
        # Rewrite config with auto_log_enabled=False
        config_path = isolated_home / ".claude" / "obsidian-brain-config.json"
        cfg = json.loads(config_path.read_text())
        cfg["auto_log_enabled"] = False
        config_path.write_text(json.dumps(cfg))

        result = _run_cli(
            "--jsonl", str(_FIXTURES / "short-session-14msg-truncated.jsonl"),
            "--cwd", _CWD,
            "--json",
            env_extra={"HOME": str(isolated_home), "_REAL_VAULT_GUARD": "1"},
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        out = json.loads(result.stdout)
        # #123 universal-emit means we get a real outcome, NOT the sentinel.
        assert out["outcome"] == "SKIPPED_AUTO_LOG_OFF", (
            f"expected SKIPPED_AUTO_LOG_OFF (proves #123 universal-emit holds), "
            f"got {out['outcome']!r}. If this is NO_LOG_LINE_EMITTED, #123 regressed."
        )

    def test_dry_run_intercepts_write_vault_note_call(self, isolated_home):
        """The above-threshold fixture reaches the write recorder in dry-run mode."""
        fixture = _FIXTURES / "long-session-above-threshold.jsonl"
        result = _run_cli(
            "--jsonl", str(fixture),
            "--cwd", _CWD,
            "--dry-run",
            "--json",
            env_extra={"HOME": str(isolated_home), "_REAL_VAULT_GUARD": "1"},
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        out = json.loads(result.stdout)
        # The fixture should pass thresholds and reach write_vault_note.
        # Regression guard (R2 fix): _record_call must return None, not True.
        # Returning True falsely triggers WRITE_FAILED under Optional[str] contract
        # (caller checks `if write_err is not None:`).
        assert out["outcome"] == "OK_RAW_NOTE_ONLY", (
            f"expected OK_RAW_NOTE_ONLY from dry-run with healthy fixture, "
            f"got outcome={out['outcome']!r}. "
            f"If WRITE_FAILED: _record_call in replay-sessionend.py returned True "
            f"instead of None (truthy triggers write-error path). "
            f"hook_log_line={out.get('hook_log_line')!r}"
        )
        # Dry-run should record the call with correct (path, len) tuple.
        assert len(out["vault_writes"]) >= 1, (
            f"expected dry-run to record at least one write_vault_note call; "
            f"if 0, the patch isn't intercepting (regression in dual-namespace patching)"
        )
        # Path should look like vault/sessions/<filename>.md
        recorded_path, recorded_len = out["vault_writes"][0]
        assert "/sessions/" in recorded_path and recorded_path.endswith(".md"), (
            f"recorded path malformed: {recorded_path!r} — _record_call signature regression?"
        )
        assert recorded_len > 100, (
            f"recorded content length {recorded_len} too small — likely captured "
            f"len(folder_string) instead of len(content) (the bug Copilot R2 caught)"
        )
        # And no real .md file written to disk.
        sessions_dir = isolated_home / "vault" / "sessions"
        assert not list(sessions_dir.glob("*.md")), (
            f"--dry-run should not touch disk; found: {list(sessions_dir.glob('*.md'))}"
        )


_BELOW_THRESHOLD = [
    ("long-session-truncated.jsonl", _CWD, "1"),
    ("short-session-14msg-truncated.jsonl", _CWD, "1"),
    ("short-session-5msg-truncated.jsonl", _CWD, "0"),
    ("worktree-deleted-a.jsonl", _CWD + "--issue-a", "2"),
    ("worktree-deleted-b.jsonl", _CWD + "--issue-b", "2"),
]


class TestReplayCliSessionEnd:
    @pytest.mark.parametrize("fixture,cwd,expected_msgs", _BELOW_THRESHOLD)
    def test_sessionend_fixture_skipped_below_threshold(
        self, isolated_home, fixture, cwd, expected_msgs
    ):
        result = _run_cli("--jsonl", str(_FIXTURES / fixture), "--cwd", cwd, "--json")
        assert result.returncode == 0, result.stderr
        out = json.loads(result.stdout)
        assert out["outcome"] == "SKIPPED_BELOW_THRESHOLD", out
        assert out["msgs"] == expected_msgs
        assert out["vault_writes"] == []

    def test_sessionend_fixture_above_threshold(self, isolated_home):
        fixture = _FIXTURES / "long-session-above-threshold.jsonl"
        result = _run_cli("--jsonl", str(fixture), "--cwd", _CWD, "--json")
        assert result.returncode == 0, result.stderr
        out = json.loads(result.stdout)
        assert out["outcome"] == "OK_RAW_NOTE_ONLY", out
        assert out["msgs"] == "3"
        assert float(out["dur"]) == 1841
        assert len(out["vault_writes"]) == 1
        path, _ = out["vault_writes"][0]
        assert list((isolated_home / "vault" / "sessions").glob("*.md")) == [Path(path)]


REAPER_FIXTURES = [
    ("long-session-above-threshold.jsonl", _CWD, "REAPED_OK"),
    *((name, cwd, "SKIPPED_BELOW_THRESHOLD") for name, cwd, _ in _BELOW_THRESHOLD),
]


class TestReplayCliReaper:
    @pytest.mark.parametrize("fixture_name,cwd,expected_event", REAPER_FIXTURES)
    def test_replay_cli_reaper_mode(self, isolated_home, fixture_name, cwd, expected_event):
        fixture = _FIXTURES / fixture_name
        assert fixture.exists()
        result = _run_cli(
            "--jsonl", str(fixture), "--cwd", cwd, "--mode", "reaper", "--dry-run", "--json",
        )
        assert result.returncode == 0, result.stderr
        out = json.loads(result.stdout)
        assert out["outcome"] == expected_event, out
        assert out["reaped"] == (1 if expected_event == "REAPED_OK" else 0)
        if expected_event == "REAPED_OK":
            assert list((isolated_home / "vault").rglob("*.md")) == []


# -------------------- TestFixtureIntegrity --------------------

class TestFixtureIntegrity:
    def test_all_committed_fixtures_parse_with_read_transcript(self):
        """Every committed fixture must round-trip through production parsers."""
        hooks_dir = _REPO_ROOT / "hooks"
        if str(hooks_dir) not in sys.path:
            sys.path.insert(0, str(hooks_dir))
        from obsidian_utils import extract_session_metadata, read_transcript  # type: ignore

        fixtures = sorted(_FIXTURES.glob("*.jsonl"))
        assert len(fixtures) == 6, f"expected 6 fixtures, found {len(fixtures)}: {fixtures}"
        for fixture in fixtures:
            msgs = read_transcript(str(fixture))
            meta = extract_session_metadata(msgs, "/fake/cwd")
            assert isinstance(msgs, list), f"{fixture.name}: read_transcript returned non-list"
            assert len(msgs) == len(fixture.read_bytes().splitlines()) > 0, fixture.name
            assert "session_start" in meta or "duration_minutes" in meta, \
                f"{fixture.name}: metadata missing session_start/duration_minutes"
            assert fixture.stat().st_size <= 102_400, \
                f"{fixture.name} is {fixture.stat().st_size} bytes (>100 KB cap)"


class TestSyntheticCorpus:
    def test_generator_is_byte_identical(self, tmp_path):
        result = subprocess.run(
            [sys.executable, str(_FIXTURES / "generate.py"), "--out", str(tmp_path)],
            capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
        committed = {p.name for p in _FIXTURES.glob("*.jsonl")}
        assert {p.name for p in tmp_path.glob("*.jsonl")} == committed
        for name in committed:
            assert (tmp_path / name).read_bytes() == (_FIXTURES / name).read_bytes(), name

    def test_no_home_paths_in_corpus(self):
        files = [*sorted(_FIXTURES.glob("*.jsonl")), _FIXTURES / "README.md"]
        assert len(files) == 7
        total_bytes = 0
        for path in files:
            data = path.read_bytes()
            total_bytes += len(data)
            text = data.decode("utf-8")
            assert _home_path_hits(text) == [], path.name
            if path.suffix == ".jsonl":
                # Decode each line so JSON escapes cannot hide a path.
                # Split on b"\n" only: U+2028 inside a JSON string is valid.
                for n, raw_line in enumerate(data.split(b"\n"), 1):
                    if not raw_line:
                        continue
                    line = raw_line.decode("utf-8")
                    for string in _json_strings(json.loads(line)):
                        assert _home_path_hits(string) == [], f"{path.name}:{n}"
        assert total_bytes > 0

    def test_truncation_markers_come_from_capture_script(self):
        # generate.py uses the capture script's own builder, so
        # test_generator_is_byte_identical catches any change to its fields.
        capture_path = _REPO_ROOT / "scripts" / "dev-test" / "capture-jsonl-fixture.py"
        spec = importlib.util.spec_from_file_location("capture_jsonl_marker", capture_path)
        capture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(capture)  # type: ignore[union-attr]
        names = {
            "long-session-truncated.jsonl",
            "short-session-14msg-truncated.jsonl",
            "short-session-5msg-truncated.jsonl",
        }
        built_keys = set(next(
            r for r in capture._build_truncated(
                [{"type": "user", "n": i} for i in range(5)], 1, 1, 5, 100)
            if r.get("type") == "truncated"))
        for name in sorted(names):
            raw = (_FIXTURES / name).read_bytes()
            records = [json.loads(ln.decode("utf-8")) for ln in raw.split(b"\n") if ln]
            markers = [r for r in records if r.get("type") == "truncated"]
            assert len(markers) == 1, name
            assert type(markers[0]["original_records"]) is int, name
            assert markers[0]["original_records"] > len(records), name
            assert type(markers[0]["original_bytes"]) is int, name
            assert markers[0]["original_bytes"] > len(raw), name
            assert set(markers[0]) == built_keys, name
            stamp = markers[0]["captured_at"]
            assert isinstance(stamp, str), name
            assert datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").strftime(
                "%Y-%m-%dT%H:%M:%SZ") == stamp, name
        rows = [{"type": "user", "n": i} for i in range(5)]
        built = [r for r in capture._build_truncated(rows, 1, 1, 5, 100)
                 if r.get("type") == "truncated"]
        assert len(built) == 1
        assert built[0]["original_records"] == 5
        assert built[0]["original_bytes"] == 100
        value = built[0]["captured_at"]
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        assert isinstance(value, str)
        assert datetime.strptime(value, fmt).strftime(fmt) == value

    @pytest.mark.parametrize("text,expected", [
        ("/Users/alice/x", ["/Users/alice"]),
        ("/home/alice/x", ["/home/alice"]),
        ("-Users-alice-dev-proj", ["-Users-alice"]),
        (r"C:\Users\alice\x", [r"C:\Users\alice"]),
        (r"c:\\Users\\alice\\x", [r"c:\\Users\\alice"]),
        ("/users/bob", ["/users/bob"]),
        ("/Users/@alice", ["/Users/@alice"]),
        (r"C%3A%5CUsers%5C%40alice", [r"C%3A%5CUsers%5C%40alice"]),
        ("-users-bob-x", ["-users-bob"]),
        ("-home-bob-dev", ["-home-bob"]),
        (r"\/home\/alice\/private", [r"\/home\/alice"]),
        (r"\/Users\/alice\/x", [r"\/Users\/alice"]),
        ("%2FUsers%2Fbob", ["%2FUsers%2Fbob"]),
        ("%2fhome%2fbob", ["%2fhome%2fbob"]),
        (r"c:\users\alice\private", [r"c:\users\alice"]),
        ("C:/Users/bob", ["C:/Users/bob"]),
        (r"C%3A%5CUsers%5Cbob", [r"C%3A%5CUsers%5Cbob"]),
        (r"c%3a%5chome%5cbob", [r"c%3a%5chome%5cbob"]),
        ("D:/home/bob", ["D:/home/bob"]),
        ("%2FUsers%2F%61lice", ["/Users/alice"]),
        ("%2Fhome%2F%62ob", ["/home/bob"]),
        ("/workspace/obsidian-brain", []),
        ("/workspace/obsidian-brain--issue-a", []),
        ("users and home", []),
    ])
    def test_home_path_detector_catches_each_form(self, text, expected):
        assert _home_path_hits(text) == expected


# -------------------- TestReaperSessionsFolderDefault (N10) --------------------


class TestReaperSessionsFolderDefault:
    """N10 (R5): _run_reaper() sessions_folder default must be 'claude-sessions',
    matching obsidian_utils._DEFAULTS['sessions_folder'], not the old wrong 'sessions'.
    """

    def test_reaper_sessions_folder_default_is_claude_sessions(self, isolated_home):
        """Config without sessions_folder key: reaper must use 'claude-sessions' as default.

        Verify by writing the REAPED_OK fixture into the isolated HOME so the reaper
        can find it, then running in --dry-run mode and asserting the recorded path
        contains 'claude-sessions', not 'sessions'.
        """
        # The isolated_home fixture writes sessions_folder="sessions" (the old wrong default).
        # Remove it from the config so the script's fallback default kicks in.
        config_path = isolated_home / ".claude" / "obsidian-brain-config.json"
        cfg = json.loads(config_path.read_text())
        del cfg["sessions_folder"]
        config_path.write_text(json.dumps(cfg))

        # Create the claude-sessions dir so the reaper can write (it's expected by the
        # production flow; --dry-run patches write_vault_note but the dir must exist for
        # _permission_canary to succeed).
        (isolated_home / "vault" / "claude-sessions").mkdir(parents=True, exist_ok=True)

        fixture = _FIXTURES / "long-session-above-threshold.jsonl"

        result = _run_cli(
            "--jsonl", str(fixture),
            "--cwd", _CWD,
            "--mode", "reaper",
            "--dry-run",
            "--json",
            env_extra={"HOME": str(isolated_home), "_REAL_VAULT_GUARD": "1"},
        )
        assert result.returncode == 0, f"stderr: {result.stderr}"
        out_lines = [ln for ln in result.stdout.strip().splitlines() if ln.startswith("{")]
        assert out_lines, f"no JSON line in stdout: {result.stdout!r}"
        outcome = json.loads(out_lines[-1])

        # The REAPED_OK fixture should produce a vault_writes entry with the right folder.
        vault_writes = outcome.get("vault_writes", [])
        assert vault_writes, (
            f"Expected at least one vault_writes entry from REAPED_OK fixture; "
            f"outcome: {outcome!r}. N10: if sessions_folder default is wrong, the "
            f"dedupe lookup targets the wrong folder and may still write."
        )
        recorded_path = vault_writes[0][0]
        assert "/claude-sessions/" in recorded_path, (
            f"Expected recorded path to contain '/claude-sessions/' (correct default); "
            f"got {recorded_path!r}. N10 regression: default was 'sessions' not 'claude-sessions'."
        )


def test_replay_resets_checkout_watermark(isolated_home, monkeypatch):
    """Replay resets the same helper path that the reaper reads."""
    import obsidian_session_reaper as reaper
    cwd = str(isolated_home / "checkout")
    path = isolated_home / "custom-watermark"
    path.write_text("9999999999")
    calls = []
    def watermark(project, recorded_cwd):
        calls.append((project, recorded_cwd))
        return path
    monkeypatch.setattr(reaper, "_watermark_path", watermark)
    observed = []
    original_read = reaper._read_watermark
    def read_watermark(candidate):
        observed.append(candidate.read_text())
        return original_read(candidate)
    monkeypatch.setattr(reaper, "_read_watermark", read_watermark)
    result = replay.main([
        "--jsonl", str(_FIXTURES / "long-session-above-threshold.jsonl"),
        "--cwd", cwd, "--mode", "reaper", "--dry-run", "--json",
    ])
    assert result == 0
    assert calls == [("checkout", cwd), ("checkout", cwd)]
    assert observed == ["0"]
