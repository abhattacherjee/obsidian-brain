"""Render a factory snapshot for /standup or save it as a timestamped vault note."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import obsidian_utils


INDEX_STALE_S = 360
SKEW_S = 60
SWEEP_STALE_S = 10800
# A hand-kept copy of MESSAGE_WINDOW in claude-code-config's factory-metrics.py; change both together.
# The sweep records a merge once it is at least 60 minutes old.
HOLD_BACK = timedelta(minutes=60)
DEFAULT_METRICS = "~/.claude/factory/metrics/scripts/factory-metrics.py"
BUCKETS = ("Running", "Stalled", "Waiting on you")


def _timestamp(value):
    if isinstance(value, str):
        try:
            if value.endswith("Z"):
                value = value[:-1] + "+00:00"
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    try:
        return value.astimezone(timezone.utc)
    except OverflowError:
        return None


def _cli_timestamp(value):
    parsed = _timestamp(value)
    if parsed is None:
        raise argparse.ArgumentTypeError("expected an ISO timestamp")
    return parsed


def _cli_date(value):
    """A YYYY-MM-DD date as local midnight, in UTC (/standup passes local dates)."""
    try:
        day = datetime.strptime(value, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("expected a YYYY-MM-DD date")
    return day.astimezone().astimezone(timezone.utc)


def _display(value):
    return value.strftime("%Y-%m-%d %H:%M UTC")


def _age(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else f"{seconds}s"


def _read_object(path):
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def _state_path(path):
    if path is None:
        return Path(obsidian_utils._SECURE_DIR) / "factory-digest-state.json"
    return Path(path).expanduser()


def _read_state(path):
    try:
        return _read_object(path)
    except (OSError, ValueError):
        return None


def _last_good_sweep(index, now):
    """When the sweep last read every repo, or None. An index too old to show still dates it."""
    sweep = index.get("sweep")
    if not isinstance(sweep, dict) or sweep.get("status") != "ok":
        return None
    last_ok = _timestamp(sweep.get("last_ok"))
    if last_ok is None or (last_ok - now).total_seconds() > SKEW_S:
        return None
    try:
        last_ok - HOLD_BACK
    except OverflowError:  # too early to hold back from, so not a usable time
        return None
    return last_ok


def _merged(path, since, until, now, last_ok):
    """The merge lines, and the time up to which every merge is recorded (None: count not known)."""
    if last_ok is None:
        recorded_to, doubt = None, "no good sweep time"
    else:
        recorded_to = last_ok - HOLD_BACK
        doubt = f"last good sweep {_age(max(0, (now - last_ok).total_seconds()))} ago"
        if (now - last_ok).total_seconds() > SWEEP_STALE_S and until > recorded_to:
            recorded_to = None
    latest = {}
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    try:
        with path.open("rb") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(row, dict) or row.get("outcome") != "merged":
                    continue
                merged = _timestamp(row.get("merged_at"))
                if merged is None or not since <= merged < until:
                    continue
                repo, pr = row.get("repo"), row.get("pr")
                if not isinstance(repo, str) or type(pr) is not int:
                    continue
                key = (repo, pr)
                written = _timestamp(row.get("written_at")) or oldest
                if key not in latest or written >= latest[key][0]:
                    latest[key] = (written, row)
    except FileNotFoundError:
        return ["- **Merged:** unknown (no runs.jsonl)"], None
    except OSError:
        return ["- **Merged:** unknown (unreadable runs.jsonl)"], None

    details = []
    policy_count = 0
    for (repo, pr), (_, row) in sorted(latest.items()):
        policy = row.get("policy_verdict") == "ALLOW" and row.get("policy_mode") == "act"
        policy_count += policy
        issues = ", ".join(map(str, row.get("issues") or []))
        label = f"{repo} #{pr}" + (f" ({issues})" if issues else "")
        details.append(f"  - {label}, by {'policy' if policy else 'you'}")
    count = len(details)
    known = recorded_to is not None
    header = f"- **Merged** since {_display(since)}: "
    if count:
        header += f"{'' if known else 'at least '}{count}"
        header += f" ({policy_count} by policy, {count - policy_count} by you)"
        header += "" if known else f", {doubt}"
    else:
        header += "0" if known else f"unknown ({doubt})"
    return [header, *details], recorded_to


def _read_index(path, now):
    """The index as read ({} if it can't be), and a warning when it is not fresh."""
    try:
        index = _read_object(path)
    except FileNotFoundError:
        return {}, "- index stale: no index.json"
    except (OSError, ValueError, RecursionError):
        return {}, "- index stale: unreadable index.json"
    ts = _timestamp(index.get("ts"))
    if ts is None:
        return index, "- index stale: invalid ts"
    age = (now - ts).total_seconds()
    if age < -SKEW_S:
        return index, f"- index stale: {_age(-age)} in the future"
    if age > INDEX_STALE_S:
        return index, f"- index stale {_age(age)}"
    return index, None


def _activity(index):
    runs = index.get("runs") or {}
    if runs.get("status") != "ok":
        return [f"- **{name}:** unknown" for name in BUCKETS]
    groups = {name: [] for name in BUCKETS}
    for run in runs.get("items", []):
        state = run.get("state", "unknown")
        issues = ", ".join(f"#{n}" for n in run.get("issues") or [])
        identifier = issues or (run.get("session_id") or "")[:8]
        label = f"{run.get('repo', '?')} {identifier}".rstrip()
        if state in ("working", "quiet"):
            bucket = "Running"
        else:
            bucket = "Waiting on you" if state == "at-gate" else "Stalled"
            label += f", {state}"
        if bucket != "Stalled" and run.get("phase") is not None:
            label += f", phase {run['phase']}"
        groups[bucket].append(label)
    waiting = groups["Waiting on you"]
    events = index.get("events") or {}
    for event in events.get("escalations", []):
        waiting.append(f"escalation: {event.get('repo', '?')} {event.get('state', '?')} ({event.get('reason', '?')})")
    for event in events.get("parks", []):
        waiting.append(f"park: {event.get('repo', '?')} {event.get('reason', '?')}")
    if index.get("stop", "off") != "off":
        waiting.append("STOP is on")
    lines = []
    for name, items in groups.items():
        lines.append(f"- **{name}:** {len(items)}")
        lines.extend(f"  - {item}" for item in items)
    return lines


def _command_json(argv, name, runner):
    try:
        result = runner(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if result.returncode:
            return {}, f"{name}-exit-{result.returncode}"
        data = json.loads(result.stdout)
        if isinstance(data, dict):
            return data, None
    except subprocess.TimeoutExpired:
        return {}, f"{name}-timeout"
    except OSError:
        return {}, f"{name}-error"
    except (ValueError, TypeError, RecursionError):
        pass
    return {}, f"{name}-bad-output"


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _spend(config, runner):
    cmd = config.get("factory_spend_cmd")
    if not cmd:
        return "- **Spend:** unknown (factory_spend_cmd not set)"
    if not isinstance(cmd, list) or not all(isinstance(arg, str) for arg in cmd):
        return "- **Spend:** unknown (invalid factory_spend_cmd)"
    data, reason = _command_json(cmd + ["--days", "1", "--json"], "spend", runner)
    totals = data.get("totals")
    total = totals.get("total") if isinstance(totals, dict) else None
    if not _number(total):
        return f"- **Spend:** unknown ({reason or 'spend-bad-output'})"
    line = f"- **Spend:** ${total:.2f} yesterday"
    baseline = config.get("factory_spend_baseline")
    if _number(baseline) and baseline > 0:
        line += f" vs baseline ${baseline:.2f} a day ({100 * total / baseline:.0f}%)"
    return line


def _lanes(config, runner):
    path = Path(config.get("factory_metrics") or DEFAULT_METRICS).expanduser()
    if not path.is_absolute():
        return None, None, "metrics-path-not-absolute"
    if not path.is_file():
        return None, None, "no-metrics"
    data, reason = _command_json([sys.executable, str(path), "lanes", "--json"], "metrics", runner)
    age = data.get("age_s") if data.get("stale") is True else None
    if not _number(age) or age < 0:
        age = None
    try:
        if not isinstance(data.get("lanes"), list):
            raise ValueError
        verdicts = {}
        for lane in data["lanes"]:
            repo, kind, verdict = lane["repo"], lane["type"], lane["next_move"]["verdict"]
            if not all(isinstance(s, str) for s in (repo, kind, verdict)):
                raise ValueError
            verdicts[f"{repo}/{kind}"] = verdict
    except (KeyError, TypeError, ValueError):
        return None, age, reason or "metrics-bad-output"
    return verdicts, age, None


def _lane_lines(verdicts, previous, reason):
    if reason:
        return [f"- **Lane verdicts:** unknown ({reason})"]
    if previous is None:
        return [f"- **Lane verdicts:** first digest, {len(verdicts)} lanes recorded"]
    changes = [f"  - {key}: {previous.get(key, '(new)')} → {value}"
               for key, value in sorted(verdicts.items()) if previous.get(key) != value]
    return [f"- **Lane verdicts changed:** {len(changes)}", *changes]


def _render(config, home, now, since, until, state, runner):
    folder = Path(home or config.get("factory_home") or "~").expanduser() / ".claude/factory"
    index_path, runs_path = folder / "index.json", folder / "runs.jsonl"
    if not index_path.exists() and not runs_path.exists():
        return "", None, None
    # Index before runs: a sweep that ends in between can repeat a merge, never hide one.
    index, warning = _read_index(index_path, now)
    last_ok = _last_good_sweep(index, now)
    merged_lines, recorded_to = _merged(runs_path, since, until, now, last_ok)
    lines = ["## Factory", "", f"_As of {_display(now)}._", "", *merged_lines]
    if warning:
        lines.append(warning)
        index = {}
    lines.extend(_activity(index))
    lines.append(_spend(config, runner))
    verdicts, age, reason = _lanes(config, runner)
    previous = (state or {}).get("verdicts")
    lines.extend(_lane_lines(verdicts, previous if isinstance(previous, dict) else None, reason))
    if index:
        if last_ok is None:
            lines.append("- metrics unknown")
        else:
            sweep_age = (now - last_ok).total_seconds()
            if sweep_age > SWEEP_STALE_S:
                age = max(sweep_age, age or 0)
    if age is not None:
        lines.append(f"- metrics stale {_age(age)}")
    return "\n".join(lines) + "\n", verdicts, recorded_to


def _unavailable(exc):
    return f"## Factory\n\n- factory digest unavailable ({type(exc).__name__})\n"


def render_section(home=None, since=None, until=None, now=None, state_path=None, runner=subprocess.run) -> str:
    """Render against the last written digest without advancing its state."""
    try:
        now = _timestamp(now) or datetime.now(timezone.utc)
        since = _timestamp(since) or now - timedelta(days=1)
        until = _timestamp(until) or now
        section, _, _ = _render(obsidian_utils.load_config(), home, now, since, until,
                                _read_state(_state_path(state_path)), runner)
        return section
    except Exception as exc:
        return _unavailable(exc)


def _save_state(path, state):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(temp, path)
    except Exception:
        os.unlink(temp)
        raise


def _write(args, now, runner):
    config = obsidian_utils.load_config()
    path = _state_path(args.state)
    state = _read_state(path)
    previous = state or {}
    since = _timestamp(previous.get("ts"))
    if since is None or since > now:
        since = now - timedelta(days=1)
    render_failed = False
    try:
        section, verdicts, recorded_to = _render(config, args.home, now, since, now, state, runner)
    except Exception as exc:
        section = _unavailable(exc)
        render_failed = True
    if not section:
        print("no factory data")
        return "empty"
    vault = config.get("vault_path")
    if not vault:
        raise ValueError("vault_path not set")
    folder = config["insights_folder"]
    filename = now.strftime("%Y-%m-%d-factory-digest-%H%M.md")
    content = (f"---\ntype: claude-standup\ndate: {now.date()}\n"
               "tags: [claude/standup, claude/auto, claude/topic/factory]\n---\n\n"
               f"# Factory digest {_display(now)}\n\n{section}")
    error = obsidian_utils.write_vault_note(vault, folder, filename, content)
    if error:
        raise OSError(error)
    if not render_failed:
        # The next digest starts where the record is complete, not at now, or a merge that is
        # recorded later would be in no digest. An unknown count keeps this digest's start.
        # The window includes its start, and a merge made at recorded_to is already listed.
        start = since if recorded_to is None else max(since, recorded_to + timedelta(microseconds=1))
        new_state = {"v": 1, "ts": start.isoformat().replace("+00:00", "Z")}
        if not isinstance(verdicts, dict):
            verdicts = previous.get("verdicts")
        if isinstance(verdicts, dict):
            new_state["verdicts"] = verdicts
        _save_state(path, new_state)
    print(f"OK: {Path(vault) / folder / filename}")
    return "written"


def main(argv=None, runner=subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("render", "write"):
        command = commands.add_parser(name)
        command.add_argument("--now", type=_cli_timestamp)
        command.add_argument("--home")
        command.add_argument("--state")
        if name == "render":
            command.add_argument("--since", type=_cli_timestamp)
            command.add_argument("--until", type=_cli_timestamp)
            command.add_argument("--since-date", type=_cli_date,
                                 help="local date; the window starts at its midnight")
            command.add_argument("--until-date", type=_cli_date,
                                 help="local date; the window ends at the next midnight")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code
    if args.command == "render":
        if args.since_date is not None:
            args.since = args.since or args.since_date
        if args.until_date is not None:
            # Local midnight after the last day, so DST days keep their real length.
            day = datetime.strptime(args.until_date.astimezone().strftime("%Y-%m-%d"), "%Y-%m-%d")
            args.until = args.until or (day + timedelta(days=1)).astimezone().astimezone(timezone.utc)
    now = args.now or datetime.now(timezone.utc)
    try:
        if args.command == "write":
            outcome = _write(args, now, runner)
        else:
            section = render_section(home=args.home, since=args.since, until=args.until, now=now,
                                     state_path=args.state, runner=runner)
            print(section, end="")
            outcome = "rendered" if section else "empty"
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        outcome = "error"
    try:
        obsidian_utils.append_event_log("FactoryDigest", dict(command=args.command, outcome=outcome))
    except Exception:
        pass
    return int(outcome == "error")


if __name__ == "__main__":
    sys.exit(main())
