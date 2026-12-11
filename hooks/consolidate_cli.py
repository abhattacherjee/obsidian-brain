"""Thin CLI backing the /consolidate skill: batch agglomerative clustering of
unassigned notes into named themes, plus stats/split/merge sub-commands.

Imports the heavy lifting from clustering.py (pure math), themes.py (schema
helpers), and obsidian_utils.generate_theme_names (Haiku naming). Prints
KEY=VALUE lines for SKILL.md to parse; never prints note bodies.

All DB connections go through vault_index._connect (not raw sqlite3.connect)
to satisfy the #192 guard.
"""

from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from typing import List, NamedTuple, Optional

from obsidian_utils import load_config, generate_theme_names
from vault_index import _connect, _default_db_path
import clustering
import themes


class SplitPlan(NamedTuple):
    ok: bool
    reason: str
    threshold: Optional[float]
    subclusters: List[List[str]]
    kept: int
    orphaned: int


def plan_split(
    items: List[tuple[str, dict[str, float]]], total_members: int, threshold: float, min_size: int,
) -> SplitPlan:
    """Choose the lowest qualifying threshold that keeps the most members."""
    if threshold > 0.95:
        candidates = [threshold]
    else:
        # Round the step count so float error doesn't drop a final step at 0.95.
        steps = int(round((0.95 - threshold) / 0.05, 12))
        candidates = [round(threshold + 0.05 * k, 2) for k in range(steps + 1)]

    best_threshold = None
    best_clusters = []
    kept = 0
    for candidate in candidates:
        clusters = clustering.cluster_vectors(items, threshold=candidate, min_cluster_size=min_size)
        if len(clusters) < 2:
            continue
        count = sum(len(cluster) for cluster in clusters)
        if count > kept:
            best_threshold = candidate
            best_clusters = clusters
            kept = count

    if best_threshold is None:
        return SplitPlan(False, "no_subclusters", None, [], 0, total_members)

    orphaned = total_members - kept
    ok = orphaned * 2 <= total_members
    return SplitPlan(ok, "split" if ok else "would_orphan", best_threshold, best_clusters, kept, orphaned)


def _split_members(conn: sqlite3.Connection, theme_id: int):
    items = themes._theme_member_vectors(conn, theme_id)
    total_members = conn.execute(
        "SELECT COUNT(*) FROM theme_members WHERE theme_id = ?", (theme_id,),
    ).fetchone()[0]
    return items, total_members


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fallback_name(centroid: dict) -> tuple[str, str]:
    top = sorted(centroid.items(), key=lambda kv: -kv[1])[:3]
    terms = [t for t, _ in top] or ["untitled"]
    return " / ".join(terms), ""


def _partition_by_project(rows):
    buckets = {}
    for path, proj, vec in rows:
        buckets.setdefault(proj, []).append((path, vec))
    return buckets


def run_consolidate(full: bool = False) -> None:
    config = load_config()
    if not config.get("vault_path"):
        print("ERROR: vault_path not configured", file=sys.stderr)
        sys.exit(1)
    db = _default_db_path()
    threshold = float(config.get("consolidate_cluster_threshold", 0.5))
    min_size = int(config.get("consolidate_min_cluster_size", 3))

    try:
        # --- Step 1: read source rows BEFORE any write ---
        # For --full, use all vectorized notes (wipe is deferred until after planning).
        # For incremental, only unassigned notes.
        if full:
            rows = themes.get_all_vectorized_notes(db)
        else:
            rows = themes.get_unassigned_notes(db)
        print(f"SCANNED={len(rows)}" if full else f"UNASSIGNED={len(rows)}")
        buckets = _partition_by_project(rows)

        # --- Step 2: build the ENTIRE plan in-memory, NO DB writes yet ---
        plan = []  # list of (proj, name, summary, centroid, members)
        now = _now_iso()
        for proj, items in sorted(buckets.items(), key=lambda kv: (kv[0] is not None, kv[0] or "")):
            clusters = clustering.cluster_vectors(items, threshold=threshold, min_cluster_size=min_size)
            if not clusters:
                continue
            vec_by_path = dict(items)
            centroids = [themes.compute_centroid([vec_by_path[p] for p in c]) for c in clusters]
            payload = [
                {"top_terms": [t for t, _ in sorted(cen.items(), key=lambda kv: -kv[1])[:10]],
                 "sample_titles": cl[:5]}
                for cen, cl in zip(centroids, clusters)
            ]
            names, reason = generate_theme_names(payload, model=config.get("summary_model", "haiku"))
            if reason is not None:
                print(f"NAMING_FALLBACK={reason} project={proj}", file=sys.stderr)
                names = None

            for i, cl in enumerate(clusters):
                cen = centroids[i]
                if names and i < len(names):
                    name, summary = names[i]["name"], names[i]["summary"]
                else:
                    name, summary = _fallback_name(cen)
                members = [(p, vec_by_path[p]) for p in cl]
                plan.append((proj, name, summary, cen, members))

        # --- Step 3: ONE transaction — wipe (if full) then create all themes ---
        conn = _connect(db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            # #458: drop provisional members of existing themes (0 when none are provisional;
            # a note demoted later is removed at the next run).
            pruned = themes.prune_provisional_members(conn, now)
            if full:
                conn.execute("DELETE FROM theme_members")
                conn.execute("DELETE FROM themes")
            for proj, name, summary, cen, members in plan:
                themes.create_theme(conn, name, summary, cen, members, proj, now)
            themes.recompute_activation(conn, now)
            conn.commit()
        finally:
            conn.close()

        print(f"PRUNED_PROVISIONAL={pruned}")
        created = len(plan)
        conn = _connect(db)
        try:
            total = conn.execute("SELECT COUNT(*) FROM themes").fetchone()[0]
        finally:
            conn.close()
        print(f"CREATED={created} THEMES_TOTAL={total}")

    except (sqlite3.Error, RuntimeError, ValueError, TypeError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        sys.exit(1)


def run_stats() -> None:
    config = load_config()
    db = _default_db_path()
    try:
        st = themes.theme_stats(db)
        print(f"THEMES={st['themes']}")
        print(f"MEMBERS={st['members']}")
        print(f"UNASSIGNED={st['unassigned']}")
        print(f"PROVISIONAL_UNASSIGNED={st['provisional_unassigned']}")
        for t in st["largest"]:
            print(f"LARGEST id={t['id']} count={t['note_count']} name={t['name']}")
        nudge = int(config.get("consolidate_unassigned_threshold", 50))
        if st["unassigned"] > nudge:
            print(f"NUDGE unassigned={st['unassigned']} exceeds {nudge}; run /consolidate")
        # Check the oversized themes among the five already listed.
        max_size = int(config.get("consolidate_max_theme_size", 120))
        for t in st["largest"]:
            if t["note_count"] <= max_size:
                continue
            theme_id = t["id"]
            print(f"WARN theme id={theme_id} has {t['note_count']} members (>{max_size} soft cap)")
            threshold = float(config.get("consolidate_cluster_threshold", 0.5))
            min_size = int(config.get("consolidate_min_cluster_size", 3))
            with closing(_connect(db)) as conn:
                conn.execute("BEGIN")
                items, total_members = _split_members(conn, theme_id)
            plan = plan_split(items, total_members, threshold, min_size)
            if plan.ok:
                print(f"  -> consider: /consolidate split {theme_id} "
                      f"(kept={plan.kept} orphaned={plan.orphaned} threshold={plan.threshold:.2f})")
            elif plan.reason == "would_orphan":
                print("  -> no split: a split would leave more than half the members "
                      f"without a theme (reason=would_orphan kept={plan.kept} "
                      f"orphaned={plan.orphaned})")
            else:
                print(f"  -> no split: one dense topic (reason={plan.reason})")
    except (sqlite3.Error, RuntimeError, ValueError, TypeError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        sys.exit(1)


def run_merge(a: int, b: int) -> bool:
    """Return False when nothing was merged, so a direct run can exit 1 (#460)."""
    if a == b:
        print(f"ERROR cannot merge a theme with itself a={a}")
        return False
    db = _default_db_path()
    try:
        ok = themes.merge_themes(db, a, b, _now_iso())
        if ok:
            # merge_themes owns its own connection; refresh activation in a
            # fresh short write transaction so the surviving theme reflects
            # its merged membership recency.
            conn = _connect(db)
            try:
                conn.execute("BEGIN IMMEDIATE")
                themes.recompute_activation(conn, _now_iso())
                conn.commit()
            finally:
                conn.close()
        print(f"MERGED a={a} b={b}" if ok else f"ERROR theme(s) not found a={a} b={b}")
        return bool(ok)
    except (sqlite3.Error, RuntimeError, ValueError, TypeError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        sys.exit(1)


def run_split(theme_id: int) -> bool:
    """Return False when the theme is not found, so a direct run can exit 1 (#460)."""
    config = load_config()
    db = _default_db_path()
    threshold = float(config.get("consolidate_cluster_threshold", 0.5))
    min_size = int(config.get("consolidate_min_cluster_size", 3))

    try:
        with closing(_connect(db)) as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT project FROM themes WHERE id = ?", (theme_id,)).fetchone()
            if row is None:
                print(f"ERROR theme {theme_id} not found")
                return False
            project = row[0]
            items, total_members = _split_members(conn, theme_id)

        plan = plan_split(items, total_members, threshold, min_size)
        if plan.threshold is None:
            print(f"NO_SPLIT theme={theme_id} subclusters=0 reason=no_subclusters")
            return True
        subclusters = plan.subclusters
        if not plan.ok:
            print(f"NO_SPLIT theme={theme_id} subclusters={len(subclusters)} reason={plan.reason} "
                  f"kept={plan.kept} orphaned={plan.orphaned} threshold={plan.threshold:.2f}")
            return True

        vec_by_path = dict(items)
        centroids = [themes.compute_centroid([vec_by_path[p] for p in c]) for c in subclusters]
        payload = [{"top_terms": [t for t, _ in sorted(c.items(), key=lambda kv: -kv[1])[:10]],
                    "sample_titles": cl[:5]} for c, cl in zip(centroids, subclusters)]
        names, reason = generate_theme_names(payload, model=config.get("summary_model", "haiku"))
        if reason is not None:
            names = None

        now = _now_iso()
        conn = _connect(db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM theme_members WHERE theme_id = ?", (theme_id,))
            conn.execute("DELETE FROM themes WHERE id = ?", (theme_id,))
            for i, cl in enumerate(subclusters):
                cen = centroids[i]
                name, summary = (names[i]["name"], names[i]["summary"]) if names else _fallback_name(cen)
                themes.create_theme(conn, name, summary, cen, [(p, vec_by_path[p]) for p in cl], project, now)
            conn.commit()
        finally:
            conn.close()
        print(f"SPLIT theme={theme_id} into={len(subclusters)} kept={plan.kept} "
              f"orphaned={plan.orphaned} threshold={plan.threshold:.2f}")
        return True

    except (sqlite3.Error, RuntimeError, ValueError, TypeError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        sys.exit(1)


USAGE = "usage: consolidate_cli.py [--full] | stats | split <theme_id> | merge <a> <b>"


def main(argv: Optional[List[str]] = None) -> int:
    """Dispatch a direct run the same way the /consolidate skill does (#460).

    Before this, running the file directly did nothing and exited 0.
    """
    args = sys.argv[1:] if argv is None else argv
    # Parse every argument before dispatching, so a ValueError from config
    # inside a run_* call is never reported as a usage error.
    try:
        if not args or args == ["--full"]:
            call = lambda: run_consolidate(full=bool(args))  # noqa: E731
        elif args == ["stats"]:
            call = run_stats
        elif len(args) == 2 and args[0] == "split":
            theme_id = int(args[1])
            call = lambda: run_split(theme_id)  # noqa: E731
        elif len(args) == 3 and args[0] == "merge":
            a, b = int(args[1]), int(args[2])
            call = lambda: run_merge(a, b)  # noqa: E731
        else:
            raise ValueError(args)
    except ValueError:
        print(USAGE, file=sys.stderr)
        return 2
    # run_split/run_merge return False on a not-found or self-merge ERROR line.
    return 1 if call() is False else 0


if __name__ == "__main__":
    sys.exit(main())
