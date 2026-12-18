"""Calendar tree and read-only rendering for a project's session timeline."""

from __future__ import annotations

import re
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from typing import Iterable, Iterator

import timeline_store
import vault_index
from obsidian_utils import RAW_SUMMARY_MARKER, load_config, slugify

PROMPT_VERSION = "t1"
SPANS = {1: 1, 2: 7, 3: 30, 4: 91}


@dataclass(frozen=True)
class Leaf:
    path: str
    day: date
    summary: str
    text: str

    @property
    def basename(self) -> str:
        return Path(self.path).stem

    @property
    def fingerprint(self) -> str:
        return f"{self.basename}\t{self.day.isoformat()}\t{_hash(self.text)[:16]}"


@dataclass(frozen=True)
class Period:
    label: str
    level: int
    start: date
    end: date
    children: tuple[Period, ...]
    leaves: tuple[Leaf, ...]
    fingerprint: str


def _hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def period_labels(day: date) -> tuple[str, str, str, str]:
    """Return the day, ISO week, Thursday-owned month and quarter."""
    thursday = day + timedelta(days=3 - day.weekday())
    week_year, week, _ = day.isocalendar()
    return (
        day.isoformat(),
        f"{week_year:04d}-W{week:02d}",
        f"{thursday.year:04d}-{thursday.month:02d}",
        f"{thursday.year:04d}-Q{(thursday.month - 1) // 3 + 1}",
    )


def _month_edge(year: int, month: int, *, first: bool) -> date:
    if first:
        start = date(year, month, 1)
        thursday = start + timedelta(days=(3 - start.weekday()) % 7)
        return thursday - timedelta(days=3)
    end = date(year, month, monthrange(year, month)[1])
    thursday = end - timedelta(days=(end.weekday() - 3) % 7)
    return thursday + timedelta(days=3)


def _bounds(label: str, level: int) -> tuple[date, date]:
    if level == 1:
        day = date.fromisoformat(label)
        return day, day
    year, suffix = label.split("-")
    if level == 2:
        return (
            date.fromisocalendar(int(year), int(suffix[1:]), 1),
            date.fromisocalendar(int(year), int(suffix[1:]), 7),
        )
    if level == 3:
        first_month = last_month = int(suffix)
    else:
        last_month = int(suffix[1:]) * 3
        first_month = last_month - 2
    return (
        _month_edge(int(year), first_month, first=True),
        _month_edge(int(year), last_month, first=False),
    )


def build_tree(leaves: Iterable[Leaf]) -> tuple[Period, ...]:
    """Group nonempty periods from oldest to newest."""
    grouped = defaultdict(list)
    for leaf in sorted(leaves, key=lambda leaf: (leaf.day, leaf.basename, leaf.path)):
        grouped[period_labels(leaf.day)].append(leaf)

    def group(items, level):
        if level == 0:
            return tuple(
                Period(leaf.basename, 0, leaf.day, leaf.day, (), (leaf,), leaf.fingerprint)
                for _, day_leaves in items
                for leaf in day_leaves
            )
        by_label = defaultdict(list)
        for labels, day_leaves in items:
            by_label[labels[level - 1]].append((labels, day_leaves))
        periods = []
        for label, members in sorted(by_label.items()):
            children = group(members, level - 1)
            start, end = _bounds(label, level)
            period_leaves = tuple(leaf for child in children for leaf in child.leaves)
            inputs = (
                [leaf.fingerprint for leaf in period_leaves]
                if level <= 2
                else [f"{child.label}\n{child.fingerprint}" for child in children]
            )
            fingerprint = _hash("\n".join([PROMPT_VERSION, label, *inputs]))
            periods.append(Period(label, level, start, end, children, period_leaves, fingerprint))
        return tuple(periods)

    return group(list(grouped.items()), 4)


def _walk(nodes: Iterable[Period]) -> Iterator[Period]:
    for node in nodes:
        yield node
        yield from _walk(node.children)


def fit_cover(tree: tuple[Period, ...], budget: int, today: date) -> tuple[Period, ...]:
    """Fit the time-faded cover and spend spare lines on the newest periods."""
    if budget < 1:
        raise ValueError("budget must be positive")

    def age(node):
        return max(0, (today - node.end).days)

    def cover(nodes, alpha):
        for node in nodes:
            if len(node.leaves) == 1:
                yield from cover(node.children, alpha) if node.children else (node,)
            elif SPANS[node.level] <= alpha * age(node):
                yield node
            else:
                yield from cover(node.children, alpha)

    initial = tuple(cover(tree, 0))
    if len(initial) <= budget:
        return initial

    candidates = sorted({
        Fraction(SPANS[node.level], age(node))
        for node in _walk(tree)
        if node.level and age(node)
    })
    low, high = 0, len(candidates)
    while low < high:
        middle = (low + high) // 2
        if len(tuple(cover(tree, candidates[middle]))) <= budget:
            high = middle
        else:
            low = middle + 1

    if low == len(candidates):
        coarsest = tuple(cover(tree, candidates[-1])) if candidates else initial
        cut = len(coarsest) - budget + 1
        omitted = coarsest[:cut]
        overflow = Period(
            "earlier", -1, omitted[0].start, omitted[-1].end, omitted,
            tuple(leaf for node in omitted for leaf in node.leaves), "",
        )
        return (overflow, *coarsest[cut:])

    result = list(cover(tree, candidates[low]))
    while True:
        newest = next((i for i in range(len(result) - 1, -1, -1) if result[i].children), None)
        if newest is None:
            return tuple(result)
        children = list(cover(result[newest].children, candidates[low]))
        if len(result) - 1 + len(children) > budget:
            return tuple(result)
        result[newest:newest + 1] = children


def needed_periods(cover: Iterable[Period]) -> tuple[Period, ...]:
    """Return displayed rollups and the week/month rows their parents need."""
    def visit(node):
        if node.level <= 0 or len(node.leaves) < 2:
            return
        if node.level <= 2 and not any(leaf.text for leaf in node.leaves):
            return
        if node.level >= 3:
            for child in node.children:
                yield from visit(child)
        yield node

    return tuple(period for node in cover for period in visit(node))


def _section(body: str, heading: str) -> str:
    match = re.search(rf"^## {heading}[ \t]*\r?$\n(.*?)(?=^## |\Z)", body, re.M | re.S)
    return match[1].strip() if match else ""


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    prefix = text[:limit - 1]
    if not text[limit - 1].isspace():
        prefix = prefix.rsplit(" ", 1)[0] if " " in prefix else ""
    return prefix.rstrip() + "…"


def _leaf(path: str, day: date, body: str) -> Leaf:
    section = _section(body, "Summary")
    summary = " ".join(re.split(r"\r?\n[ \t]*\r?\n", section, maxsplit=1)[0].split())
    if not summary or RAW_SUMMARY_MARKER in summary:
        return Leaf(path, day, "", "")
    decisions = []
    for line in _section(body, "Key Decisions").splitlines():
        bullet = re.match(r"^\s*[-*+]\s+(.+)", line)
        if bullet:
            decision = " ".join(bullet[1].split())
            if decision.rstrip(".").casefold() != "none noted":
                decisions.append(_cut(decision, 80))
    text = _cut(summary, 240)
    if decisions:
        text += " Decisions: " + "; ".join(decisions[:2])
    return Leaf(path, day, summary, text)


def load_leaves(db_path: str, project: str) -> tuple[Leaf, ...]:
    rows = []
    for path, raw_day, status, body in vault_index.timeline_notes(db_path, "leaves", (project,)):
        try:
            day = date.fromisoformat(raw_day)
        except (TypeError, ValueError):
            continue
        rows.append((path, day, status, body))
    incomplete = tuple(
        path for path, _, status, body in rows
        if status == "summarized" and not _section(body or "", "Summary")
    )
    full_bodies = {
        path: body for path, _, _, body in
        vault_index.timeline_notes(db_path, "leaves", (project,), incomplete)
    } if incomplete else {}
    return tuple(_leaf(path, day, full_bodies.get(path, body) or "") for path, day, _, body in rows)


def row_state(period: Period, row: dict | None) -> str:
    if row is None or row["status"] == "pending":
        return "missing"
    matches = row["fingerprint"] == period.fingerprint
    if row["status"] == "ok":
        return "fresh" if matches else "stale"
    return "failed" if matches else "missing"


def _plain(text: str) -> str:
    def unlink(match):
        return match[1].rsplit("|", 1)[-1]

    return " ".join(re.sub(r"\[\[([^\[\]]*)\]\]", unlink, text).replace("[[", "").split())


def _sentence(leaf: Leaf, limit: int) -> str:
    first = re.split(r"(?<=[.!?])\s+", _plain(leaf.summary), maxsplit=1)[0]
    return _cut(first, limit)


def _child_entry(period: Period, rows: dict) -> tuple[str, str]:
    if len(period.leaves) == 1:
        leaf = period.leaves[0]
        text = _sentence(leaf, 140) or "(not summarized yet)"
        return f"{text} [[{leaf.basename}]]", "session"
    if period.level <= 2 and not any(leaf.text for leaf in period.leaves):
        return "not summarized yet", "empty"
    row = rows.get(period.label)
    state = row_state(period, row)
    if state in {"fresh", "stale"}:
        text = _plain(row["line"])
        return (text + " (stale)" if state == "stale" else text), state
    leaf = period.leaves[-1]
    fallback = _sentence(leaf, 120) or "(not summarized yet)"
    return f"{fallback} (+{len(period.leaves) - 1} more, rollup pending)", state


def _range_label(period: Period) -> str:
    if period.level == 1:
        return period.label
    start = f"{period.start:%b} {period.start.day}"
    if period.start.month == period.end.month and period.start.year == period.end.year:
        end = str(period.end.day)
    else:
        end = f"{period.end:%b} {period.end.day}"
    return f"{period.label} ({start}–{end})"


def _read_view(db_path, project, today, budget):
    config = load_config(read_only=True)
    if not config["timeline_enabled"]:
        return None
    if budget is None:
        budget = config["timeline_lines"]
    if type(budget) is not int or budget < 1:
        raise ValueError("budget must be a positive integer")
    try:
        rows = timeline_store.load_rows(db_path, slugify(project), require_table=True)
    except FileNotFoundError:
        return None
    leaves = load_leaves(db_path, project)
    if len(leaves) < 6:
        return None
    tree = build_tree(leaves)
    return tree, fit_cover(tree, budget, today or date.today()), rows, leaves


def show(db_path, project, today=None, budget=None, snapshot_rows=None) -> str:
    """Render a timeline, propagating operational errors for the CLI."""
    view = _read_view(db_path, project, today, budget)
    if view is None:
        return ""
    _, cover, rows, leaves = view
    first, last = min(leaf.day for leaf in leaves), max(leaf.day for leaf in leaves)
    lines = [f"### Timeline — {len(leaves)} sessions, {first} → {last}"]
    pending = 0
    for period in cover:
        if period.level == -1:
            earlier = period.children
            first_node, last_node = earlier[0], earlier[-1]
            first_label = first_node.label if first_node.level else first_node.start.isoformat()
            last_label = last_node.label if last_node.level else last_node.end.isoformat()
            lines.append(f"- … {len(earlier)} earlier periods ({first_label} → {last_label}) — zoom to open")
            continue
        text, state = _child_entry(period, rows)
        if state == "session":
            leaf = period.leaves[0]
            lines.append(f"- {leaf.day} — {text}")
            lines.extend((snapshot_rows or {}).get(leaf.basename, ()))
        else:
            lines.append(f"- {_range_label(period)} · {len(period.leaves)} sessions — {text}")
            pending += state in {"stale", "missing", "failed"}
    if pending:
        lines.append(f"_{pending} rollups pending._")
    return "\n".join(lines)


def render(db_path, project, today=None, budget=None, snapshot_rows=None) -> str:
    """Return the optional brief section without failing the caller."""
    try:
        return show(db_path, project, today, budget, snapshot_rows)
    except Exception:
        return ""


def status(db_path: str, project: str) -> str:
    """Describe cache state for the current view and list the orphan count."""
    view = _read_view(db_path, project, None, None)
    if view is None:
        return ""
    tree, cover, rows, _ = view
    counts = dict.fromkeys(("fresh", "stale", "failed", "missing"), 0)
    for period in cover:
        _, state = _child_entry(period, rows) if period.level >= 0 else ("", "overflow")
        if state in counts:
            counts[state] += 1
    periods = {period.label for period in _walk(tree) if period.level > 0}
    pending = [row["pending_since"] for key, row in rows.items() if key in periods and row["pending_since"]]
    fields = [f"{name}: {count}" for name, count in counts.items()]
    fields.append(f"pending: {len(pending)}")
    if pending:
        fields.append(f"oldest pending: {min(pending)}")
    fields.append(f"orphan rows: {len(rows.keys() - periods)}")
    return "\n".join(fields)
