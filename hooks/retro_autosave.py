"""Decide whether /retro --ship may save without prompting."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import obsidian_utils


DEFAULT_METRICS = "~/.claude/factory/metrics/scripts/factory-metrics.py"
STATE_NAME = "retro-autosave-state.json"
MIN_RETROS = 100
WINDOW_DAYS = 60
ON_PCT = 95
OFF_PCT = 90


def _metrics_path(path):
    if path is None:
        try:
            path = obsidian_utils.load_config().get("retro_autosave_metrics")
        except Exception:
            path = None
        if not isinstance(path, str) or not path:
            path = DEFAULT_METRICS
    return os.path.expanduser(path)


def _latch_on(path):
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        return isinstance(state, dict) and state.get("auto") is True
    except (OSError, ValueError, RecursionError):
        return False


def _write_latch(path, auto, now, n, stamps):
    parent = os.path.dirname(path) or "."
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        # mkstemp requests 0o600 at creation, before any state is written.
        fd, temp = tempfile.mkstemp(dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(dict(v=1, auto=auto, ts=now.isoformat(), n=n, stamps=stamps), handle)
            os.replace(temp, path)
        except Exception:
            os.unlink(temp)
            raise
    except Exception:
        pass  # Persistence is best effort. This decision still uses the current counts.


def _result(mode, reason, n=None, stamps=None):
    result = dict(mode=mode, reason=reason, n=n, stamps=stamps)
    try:
        obsidian_utils.append_event_log("RetroAutosave", result)
    except Exception:
        pass
    return result


def decide(metrics_path, state_path, now, runner=subprocess.run) -> dict:
    path = _metrics_path(metrics_path)
    if not os.path.isabs(path):
        return _result("ask", "metrics-path-not-absolute")
    if not os.path.isfile(path):
        return _result("ask", "no-metrics")

    since = (now.astimezone(timezone.utc) - timedelta(days=WINDOW_DAYS)).date()
    try:
        process = runner(
            [sys.executable, path, "retro-gates", "--since", since.isoformat(), "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
        )
    except subprocess.TimeoutExpired:
        return _result("ask", "metrics-timeout")
    except OSError:
        return _result("ask", "metrics-error")
    except UnicodeError:
        return _result("ask", "metrics-bad-output")
    if process.returncode:
        return _result("ask", f"metrics-exit-{process.returncode}")

    try:
        save = json.loads(process.stdout)["gates"]["save"]
        n, stamps = save["n"], save["stamps"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return _result("ask", "metrics-bad-output")
    if type(n) is not int or type(stamps) is not int or not 0 <= stamps <= n:
        return _result("ask", "metrics-bad-output")

    if state_path is None:
        state_path = os.path.join(obsidian_utils._SECURE_DIR, STATE_NAME)
    if n < MIN_RETROS:
        auto, reason = False, "too-few"
    elif stamps * 100 >= ON_PCT * n:
        auto, reason = True, "rate-high"
    elif stamps * 100 < OFF_PCT * n:
        auto, reason = False, "rate-low"
    else:
        if _latch_on(state_path):
            return _result("auto", "hold-auto", n, stamps)
        return _result("ask", "hold-ask", n, stamps)

    _write_latch(state_path, auto, now, n, stamps)
    return _result("auto" if auto else "ask", reason, n, stamps)


def _aware_datetime(value):
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an ISO8601 timestamp with a timezone")
    if parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("--now requires a timezone")
    return parsed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    command = commands.add_parser("decide")
    command.add_argument("--metrics")
    command.add_argument("--state")
    command.add_argument("--now", type=_aware_datetime)
    args = parser.parse_args(argv)
    try:
        result = decide(args.metrics, args.state, args.now or datetime.now(timezone.utc))
        line = json.dumps(result)
    except Exception:
        line = json.dumps(_result("ask", "error"))
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
