"""Show, build and inspect a project's timeline. Only ``build`` refreshes the index."""

import argparse
import json
import sys
from datetime import date

import timeline
import vault_index


def _positive(value: str) -> int:
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a positive integer")


def _period(value: str) -> str:
    try:
        timeline.parse_period(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value


def _today(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("today must be YYYY-MM-DD") from exc


def run_show(project, budget=None, today=None, *, db_path=None) -> str:
    return timeline.show(db_path or vault_index._default_db_path(), project, today, budget)


def run_status(project, *, db_path=None) -> str:
    return timeline.status(db_path or vault_index._default_db_path(), project)


def run_build(project, budget=None, max_calls=None, today=None, force=False, *, db_path=None) -> str:
    """Build the pending day and week rollups and describe the run as one JSON line."""
    return json.dumps(timeline.build_rollups(
        db_path or vault_index._default_db_path(), project, today, budget, max_calls, force))


def run_forget(project, period, *, db_path=None):
    """Delete a period's rollup and its ancestors'; None while a build holds the lock."""
    return timeline.forget(db_path or vault_index._default_db_path(), project, period)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="print the timeline")
    show.add_argument("project")
    show.add_argument("--budget", type=_positive)
    show.add_argument("--today", type=_today)
    status = commands.add_parser("status", help="print rollup cache counts")
    status.add_argument("project")
    build = commands.add_parser("build", help="write the pending day and week rollups")
    build.add_argument("project")
    build.add_argument("--budget", type=_positive)
    build.add_argument("--max-calls", type=_positive)
    build.add_argument("--today", type=_today)
    build.add_argument("--force", action="store_true", help="do not wait for a batch")
    forget = commands.add_parser("forget", help="delete a period's rollup and its ancestors'")
    forget.add_argument("project")
    forget.add_argument("period", type=_period)
    args = parser.parse_args(argv)
    try:
        if args.command == "show":
            output = run_show(args.project, args.budget, args.today)
        elif args.command == "status":
            output = run_status(args.project)
        elif args.command == "build":
            output = run_build(args.project, args.budget, args.max_calls, args.today, args.force)
        else:
            deleted = run_forget(args.project, args.period)
            if deleted is None:
                print("build in progress, try again", file=sys.stderr)
                return 1
            output = f"Deleted {deleted} rollup(s)."
    except Exception as exc:
        print(f"Timeline {args.command} failed: {exc}", file=sys.stderr)
        return 1
    print(output or "Nothing to show.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
