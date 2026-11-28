#!/usr/bin/env python3
"""
Manual smoke runner for #124: replay each fixture through replay-sessionend.py
in both modes and print a colorized PASS/FAIL summary against expected outcomes.

Usage:
    python3 scripts/dev-test/test-issue-124-manual.py
"""

from __future__ import annotations

import json
import os
import subprocess
import shutil
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REPLAY = _REPO_ROOT / "scripts" / "dev-test" / "replay-sessionend.py"
_FIXTURES = _REPO_ROOT / "tests" / "fixtures" / "sessionend-replay"
_CWD = "/workspace/obsidian-brain"

_GREEN = "\033[32m"
_RED = "\033[31m"
_RESET = "\033[0m"


def _make_isolated_home(home: Path) -> Path:
    (home / ".claude").mkdir(parents=True)
    (home / "vault" / "sessions").mkdir(parents=True)
    config = {
        "vault_path": str(home / "vault"),
        "sessions_folder": "sessions",
        "min_messages": 3,
        "min_duration_minutes": 2,
        "auto_log_enabled": True,
    }
    (home / ".claude" / "obsidian-brain-config.json").write_text(json.dumps(config))
    return home


def _run(home: Path, fixture: str, mode: str, cwd: str) -> subprocess.CompletedProcess:
    flags = ["--dry-run"] if mode == "reaper" else []
    return subprocess.run(
        [sys.executable, str(_REPLAY),
         "--jsonl", str(_FIXTURES / fixture),
         "--cwd", cwd, "--mode", mode, "--json", *flags],
        capture_output=True, text=True,
        env={**os.environ, "HOME": str(home), "_REAL_VAULT_GUARD": "1"},
        cwd=str(_REPO_ROOT),
    )


CASES = [
    ("short-session-14msg-truncated.jsonl", "sessionend", _CWD, 0, "SKIPPED_BELOW_THRESHOLD"),
    ("short-session-5msg-truncated.jsonl", "sessionend", _CWD, 0, "SKIPPED_BELOW_THRESHOLD"),
    ("long-session-truncated.jsonl", "sessionend", _CWD, 0, "SKIPPED_BELOW_THRESHOLD"),
    ("long-session-truncated.jsonl", "reaper", _CWD, 0, "SKIPPED_BELOW_THRESHOLD"),
    ("worktree-deleted-a.jsonl", "reaper", _CWD + "--issue-a", 0, "SKIPPED_BELOW_THRESHOLD"),
    ("worktree-deleted-b.jsonl", "reaper", _CWD + "--issue-b", 0, "SKIPPED_BELOW_THRESHOLD"),
]


def main() -> int:
    sandbox = Path(tempfile.mkdtemp(prefix="ob-124-"))
    try:
        failures = 0
        for fixture, mode, cwd, expected_rc, expected_outcome in CASES:
            home = _make_isolated_home(sandbox / mode / fixture)
            result = _run(home, fixture, mode, cwd)
            rc_ok = result.returncode == expected_rc
            outcome_ok = True
            parse_error = None
            if expected_outcome and rc_ok:
                try:
                    parsed = json.loads(result.stdout)
                except json.JSONDecodeError as exc:
                    outcome_ok = False
                    parse_error = f"stdout not valid JSON ({exc}) — subprocess may have crashed"
                else:
                    if "outcome" not in parsed:
                        outcome_ok = False
                        parse_error = f"no 'outcome' key — output format changed? keys={list(parsed.keys())}"
                    else:
                        outcome_ok = parsed["outcome"] == expected_outcome
            passed = rc_ok and outcome_ok
            marker = f"{_GREEN}PASS{_RESET}" if passed else f"{_RED}FAIL{_RESET}"
            print(f"{marker} {mode:10s} {fixture}  rc={result.returncode}  expected_rc={expected_rc}  expected_outcome={expected_outcome}")
            if not passed:
                failures += 1
                if parse_error:
                    print(f"      ERROR: {parse_error}")
                print(f"      stdout: {result.stdout.strip()[:200]}")
                print(f"      stderr: {result.stderr.strip()[:200]}")
        print(f"\n{len(CASES) - failures}/{len(CASES)} passed")
        return 0 if failures == 0 else 1
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
