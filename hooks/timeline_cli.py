"""Inspect the indexed timeline without refreshing the vault index."""

import argparse
import sys
from datetime import date

import timeline
import vault_index


def _budget(value: str) -> int:
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("budget must be a positive integer")


def _today(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("today must be YYYY-MM-DD") from exc


def run_show(project, budget=None, today=None, *, db_path=None) -> str:
    return timeline.show(db_path or vault_index._default_db_path(), project, today, budget)


def run_status(project, *, db_path=None) -> str:
    return timeline.status(db_path or vault_index._default_db_path(), project)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="print the timeline")
    show.add_argument("project")
    show.add_argument("--budget", type=_budget)
    show.add_argument("--today", type=_today)
    status = commands.add_parser("status", help="print rollup cache counts")
    status.add_argument("project")
    args = parser.parse_args(argv)
    try:
        if args.command == "show":
            output = run_show(args.project, args.budget, args.today)
        else:
            output = run_status(args.project)
    except Exception as exc:
        print(f"Timeline {args.command} failed: {exc}", file=sys.stderr)
        return 1
    print(output or "Nothing to show.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
