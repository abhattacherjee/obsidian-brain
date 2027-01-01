"""SQLite + FTS5 vault index for fast note lookup and context-driven ranking.

Provides full-text search over Obsidian vault notes, mtime-based incremental
sync, and layered ranking for context-relevant note discovery.

DB location: ~/.claude/obsidian-brain-vault.db (outside vault, alongside config).
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

# --- #229 Slice A: TF-IDF + theme primitives moved to sibling modules.
# Re-exported here so `vault_index.<symbol>` keeps resolving for all callers,
# and so extract_keywords() (below) can use the shared _STOPWORDS. ---
from tfidf import (  # noqa: F401  (re-export shim — callers use vault_index.<symbol>)
    _STOPWORDS,
    _TOKEN_RE,
    _tokenize_for_tfidf,
    _compute_tfidf_vector,
    _cosine_similarity,
    _update_term_df,
    _reverse_fold_centroid,
)
from themes import (  # noqa: F401  (re-export shim)
    assign_to_theme,
    detect_surprise,
    _NEGATION_TERMS,
    _THEME_SIMILARITY_THRESHOLD,
)
from frontmatter import split_frontmatter, split_lines_lf_crlf
from related_select import RELATED_MAX_RETROS, select_related  # noqa: F401  (re-export; #458)

DEFAULT_IMPORTANCE = 5
# #455: auto notes capture selection did not promote. NULL (every note from
# before #455, and hand notes) stays in. ``p`` is the table alias prefix.
# Tolerant of case, quotes and an inline comment ("Provisional", provisional # x).
_SQL_TRIM_CHARS = "' \"'''"  # a space, a double quote and a single quote, as an SQL literal
NOT_PROVISIONAL_SQL = ("({p}status IS NULL OR lower(trim({p}status, " + _SQL_TRIM_CHARS + ")) NOT LIKE 'provisional%')")

IMPORTANCE_AUTO_CAPTURE = 3
IMPORTANCE_HAND_SAVED = 6
CURATED_IMPORTANCE_TYPES = ("claude-insight", "claude-decision", "claude-error-fix")

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS notes (
    path            TEXT PRIMARY KEY,
    type            TEXT NOT NULL,
    date            TEXT,
    project         TEXT,
    title           TEXT,
    source_session  TEXT,
    source_note     TEXT,
    tags            TEXT,
    status          TEXT,
    mtime           REAL NOT NULL,
    size            INTEGER,
    body            TEXT DEFAULT '',
    importance      INTEGER DEFAULT 5,
    tfidf_vector    TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    title,
    body,
    tags,
    content=''
);

CREATE TABLE IF NOT EXISTS access_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    note_path       TEXT NOT NULL,
    timestamp       REAL NOT NULL,
    context_type    TEXT NOT NULL,
    project         TEXT
);

CREATE TABLE IF NOT EXISTS themes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    summary         TEXT NOT NULL DEFAULT '',
    centroid        TEXT,
    note_count      INTEGER NOT NULL DEFAULT 0,
    activation      REAL NOT NULL DEFAULT 0.0,
    created_date    TEXT NOT NULL,
    updated_date    TEXT NOT NULL,
    project         TEXT
);

CREATE TABLE IF NOT EXISTS theme_members (
    theme_id        INTEGER NOT NULL,
    note_path       TEXT NOT NULL,
    similarity      REAL NOT NULL,
    surprise        REAL NOT NULL DEFAULT 0.0,
    added_date      TEXT NOT NULL,
    PRIMARY KEY (theme_id, note_path)
);

CREATE TABLE IF NOT EXISTS timeline_rollups (
    project_key TEXT NOT NULL,
    period TEXT NOT NULL,
    level INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'failed', 'pending')),
    line TEXT NOT NULL DEFAULT '',
    cited TEXT NOT NULL DEFAULT '[]',
    children TEXT NOT NULL DEFAULT '[]',
    leaf_count INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    fail_reason TEXT,
    model TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL,
    built_at TEXT NOT NULL,
    pending_since TEXT,
    PRIMARY KEY (project_key, period)
);

CREATE TABLE IF NOT EXISTS term_df (
    term            TEXT PRIMARY KEY,
    df              INTEGER NOT NULL
);
"""

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def _is_under(child: Path, parent: Path) -> bool:
    """True iff `child` lives inside `parent` (proper containment, not prefix match).

    Prevents sibling-prefix folders (e.g. 'claude-sessions-archive') from
    being treated as nested inside 'claude-sessions'.
    """
    return child.is_relative_to(parent)


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


def _default_db_path() -> str:
    """Return default DB path: ~/.claude/obsidian-brain-vault.db.

    Overridable via the OBSIDIAN_BRAIN_DB env var so tests, dev-test scripts,
    and subprocesses can isolate the index DB without threading db_path through
    every call site (#192).
    """
    return os.environ.get("OBSIDIAN_BRAIN_DB") or os.path.join(
        os.path.expanduser("~"), ".claude", "obsidian-brain-vault.db"
    )


# Hardcoded real production DB path, resolved once at import. The guard in
# _connect() compares against THIS (not _default_db_path(), which the
# OBSIDIAN_BRAIN_DB env override redirects), so test isolation cannot defeat
# the guard (#192).
_REAL_PROD_DB = os.path.realpath(
    os.path.join(os.path.expanduser("~"), ".claude", "obsidian-brain-vault.db")
)

# When a single _sync batch churns MORE than this fraction of the final corpus
# (inserts + deletions), the stored IDF has drifted enough to be worth an O(N)
# recompute: inserts leave early notes carrying insertion-time IDF, and
# deletions decrement df / shrink N so survivors carry pre-deletion IDF
# (#235 / G-002). Above the fraction we recompute all vectors with the final
# N/df. AT or BELOW it we deliberately do NOT — surviving notes retain their
# pre-churn IDF by design. This is bounded staleness traded against running an
# O(N) recompute on every small steady-state sync; it self-corrects on the next
# bulk churn and is fixable on demand via `/vault-reindex`. Bulk rebuild / first
# ingestion / bulk pruning trips this; small incremental syncs skip it.
_BULK_RECOMPUTE_MIN_FRACTION = 0.5


def _in_test_ctx() -> bool:
    """True when running under pytest. PYTEST_CURRENT_TEST is set automatically
    by pytest and inherited by subprocesses that copy the parent environment
    (os.environ.copy()). Production never sets this."""
    return "PYTEST_CURRENT_TEST" in os.environ


def _connect(db_path: str) -> sqlite3.Connection:
    """Open a WAL-mode connection with 5s timeout.

    Guard (#192): under a pytest context, refuse to open the REAL production
    index DB. Any test that reaches this path is leaking; fail loudly instead of
    silently polluting ~/.claude/obsidian-brain-vault.db. Both path-equality
    (realpath, catching symlinks) and inode-equality (samefile, catching hard
    links) are checked.
    """
    if _in_test_ctx():
        try:
            same_inode = (
                os.path.exists(db_path)
                and os.path.exists(_REAL_PROD_DB)
                and os.path.samefile(db_path, _REAL_PROD_DB)
            )
        except OSError:
            same_inode = False
        if os.path.realpath(db_path) == _REAL_PROD_DB or same_inode:
            raise RuntimeError(
                f"refusing to open production index DB under test context: {db_path}. "
                "Pass an isolated db_path or set OBSIDIAN_BRAIN_DB."
            )
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except BaseException:
        conn.close()  # the traceback would keep it open while ensure_index rebuilds
        raise
    conn.row_factory = sqlite3.Row
    return conn


def connect_read_only(db_path: str) -> sqlite3.Connection:
    """Open an explicit DB file for reading without creating it.

    When there is no WAL to read, immutable mode avoids creating side files.
    A WAL without its shared-memory index is refused: immutable mode would
    ignore the WAL and return wrong data. A missing file raises
    sqlite3.OperationalError instead of being created.
    """
    wal, shm = Path(db_path + "-wal"), Path(db_path + "-shm")
    has_wal = wal.is_file() and wal.stat().st_size > 0
    if has_wal and not shm.is_file():
        raise ValueError("DB has a WAL without its shared-memory index; checkpoint the copy first")
    options = "mode=ro" if has_wal else "mode=ro&immutable=1"
    uri = Path(os.path.abspath(db_path)).as_uri() + "?" + options
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)  # noqa: vault-db-connect -- read-only open of an explicit DB file; never creates it and never converts it to WAL
    conn.execute("PRAGMA query_only=ON")
    return conn


TIMELINE_COLUMNS = ("path", "date", "status", "title", "type", "project", "source_session", "body")


TIMELINE_BODY_CHARS = 6_000  # the first timeline read returns one more, to show a cut


def timeline_notes(
    db_path: str, kind: str, names: tuple[str, ...], paths: tuple[str, ...] = (),
) -> list[tuple]:
    """Read indexed sessions and optionally fetch full bodies for selected paths."""
    # obsidian_utils imports this module during startup.
    from obsidian_utils import same_project

    if kind != "leaves":
        raise ValueError(f"unknown timeline note kind: {kind}")
    base_filter = "type = 'claude-session' AND date IS NOT NULL"
    with closing(connect_read_only(db_path)) as conn:
        projects = [
            project for (project,) in conn.execute(
                f"SELECT DISTINCT project FROM notes WHERE {base_filter}"
            )
            if project is not None and any(same_project(project, name) for name in names)
        ]
        rows = []
        # Leave room for both parameter lists on SQLite builds with a 999 variable limit.
        chunks = [paths[i:i + 400] for i in range(0, len(paths), 400)] if paths else [()]
        body = "body" if paths else f"substr(body, 1, {TIMELINE_BODY_CHARS + 1})"
        for offset in range(0, len(projects), 400):
            batch = projects[offset:offset + 400]
            project_slots = ", ".join("?" for _ in batch)
            for chunk in chunks:
                path_filter = ""
                if chunk:
                    path_slots = ", ".join("?" for _ in chunk)
                    path_filter = f" AND path IN ({path_slots})"
                rows.extend(conn.execute(
                    f"SELECT path, date, status, {body} FROM notes "
                    f"WHERE {base_filter} AND project IN ({project_slots}){path_filter}",
                    (*batch, *chunk),
                ))
        return rows


def _init_schema(conn: sqlite3.Connection) -> None:
    """Create tables if they don't exist."""
    # Split and execute each statement (can't use executescript with IF NOT EXISTS
    # for virtual tables reliably in all sqlite versions)
    cur = conn.cursor()
    for stmt in _SCHEMA_SQL.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            cur.execute(stmt)
    conn.commit()


def _needs_body_migration(conn: sqlite3.Connection) -> bool:
    """Return True if the notes table is missing the body column."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()}
    return "body" not in cols


def _ensure_access_log_indexes(conn: sqlite3.Connection) -> None:
    """Create indexes on access_log if they don't exist."""
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_access_note ON access_log (note_path)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_access_time ON access_log (timestamp)"
    )
    conn.commit()


def _needs_importance_migration(conn: sqlite3.Connection) -> bool:
    """Return True if the notes table is missing the importance column."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()}
    return "importance" not in cols


def _add_importance_column(conn: sqlite3.Connection) -> None:
    """Add importance column to existing notes table."""
    conn.execute("ALTER TABLE notes ADD COLUMN importance INTEGER DEFAULT 5")
    conn.commit()


def _needs_tfidf_vector_migration(conn: sqlite3.Connection) -> bool:
    """Return True if the notes table is missing the tfidf_vector column."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()}
    return "tfidf_vector" not in cols


def _add_tfidf_vector_column(conn: sqlite3.Connection) -> None:
    """Add tfidf_vector column to existing notes table."""
    conn.execute("ALTER TABLE notes ADD COLUMN tfidf_vector TEXT")
    conn.commit()


def _ensure_theme_indexes(conn: sqlite3.Connection) -> None:
    """Create secondary indexes for themes + theme_members if missing."""
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_theme_members_note "
        "ON theme_members (note_path)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_themes_project "
        "ON themes (project)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_themes_updated "
        "ON themes (updated_date)"
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------


def _parse_note_detailed(file_path: str) -> tuple[dict | None, str | None]:
    """Parse frontmatter and body from a vault note.

    Returns ``(meta, None)`` on success — ``meta`` has keys: type, date,
    project, title, source_session, source_note, tags (comma-separated),
    status, body. Returns ``(None, reason)`` for files that can't be parsed,
    where ``reason`` is a human-readable string: ``"unreadable file: ..."``
    for an OSError, or the ``frontmatter.split_frontmatter`` error verbatim
    (covers a missing opening fence, a missing/unbounded closing fence, and
    an oversized frontmatter block).
    """
    try:
        # newline="" (universal-newline translation OFF) is required here,
        # not cosmetic: split_lines_lf_crlf below is documented to treat a
        # bare "\r" as NOT a line terminator. Opening with the default
        # newline=None translates every bare "\r" to "\n" before the
        # splitter ever sees it, silently defeating that guarantee one line
        # below. note_writer.py's _split_frontmatter gets this right; this
        # call site didn't (#277 follow-up).
        with open(file_path, "r", encoding="utf-8", errors="replace", newline="") as f:
            full_text = f.read()
    except OSError as exc:
        # exc.strerror (e.g. "No such file or directory"), NOT str(exc) --
        # str(OSError) includes the full path argument
        # ("[Errno 2] No such file or directory: '/Users/.../secret.md'"),
        # which would leak the absolute vault path into this reason string
        # and, from there, into _sync's aggregated malformed_files report.
        # The caller-supplied basename (recorded separately by _sync) is
        # the only path information this should ever emit.
        return None, f"unreadable file: {exc.strerror or type(exc).__name__}"

    lines = split_lines_lf_crlf(full_text)
    _open_fence, fm_lines, _close_fence, body_lines, split_err = split_frontmatter(lines)
    if split_err:
        return None, split_err

    # Parse frontmatter key/value pairs + a `tags:` list block.
    meta: dict = {}
    tags: list[str] = []
    in_tags = False

    for raw_line in fm_lines:
        stripped = raw_line.strip()
        if stripped.startswith("- ") and in_tags:
            tags.append(stripped[2:].strip())
            continue
        in_tags = False
        if ":" in stripped:
            key, _, val = stripped.partition(":")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key == "tags":
                in_tags = True
                continue
            meta[key] = val

    if tags:
        meta["tags"] = ",".join(tags)

    # Body: everything after the closing fence. Line terminators are
    # preserved on each element of body_lines, so join with "" — "\n".join
    # would double every blank line in the body.
    body = "".join(body_lines).strip()
    meta["body"] = body

    # Extract title from first H1 heading in body
    title = meta.get("title", "")
    if not title:
        for bl in body_lines:
            stripped = bl.strip()
            if stripped.startswith("# "):
                title = stripped[2:].strip()
                break
    meta["title"] = title

    # Handle source_session_note -> source_note (strip [[wikilink]])
    source_note_raw = meta.pop("source_session_note", None)
    if source_note_raw:
        meta["source_note"] = source_note_raw.strip("[]").replace("[[", "").replace("]]", "")

    return meta, None


def _parse_note(file_path: str) -> dict | None:
    """Parse frontmatter and body from a vault note.

    Returns dict with keys: type, date, project, title, source_session,
    source_note, tags (comma-separated), status, body.
    Every other frontmatter key is passed through as a string too, including
    source and importance, which _derive_importance reads.
    Returns None for files that can't be parsed.
    """
    return _parse_note_detailed(file_path)[0]


# ---------------------------------------------------------------------------
# Sync engine
# ---------------------------------------------------------------------------


def _frontmatter_importance(raw) -> int | None:
    """Return a plain decimal integer from 1 to 10, or None."""
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+", raw.strip()):
        return None
    value = raw.strip().lstrip("0")
    if value not in {str(n) for n in range(1, 11)}:
        return None
    return int(value)


def _derive_importance(parsed: dict, existing: int | None) -> int:
    """Return the importance to store for a note (#449).

    First match wins: a valid ``importance:`` frontmatter line (1-10, any
    type); for the curated types, 3 when ``source: auto-capture`` and 6
    otherwise; else *existing* (the session notes' Haiku score lives here);
    else 5. The note file is the source of truth, so a --full rebuild derives
    the same values for curated notes.
    """
    override = _frontmatter_importance(parsed.get("importance"))
    if override is not None:
        return override
    if parsed.get("type") in CURATED_IMPORTANCE_TYPES:
        return (IMPORTANCE_AUTO_CAPTURE if parsed.get("source") == "auto-capture"
                else IMPORTANCE_HAND_SAVED)
    return existing if existing is not None else DEFAULT_IMPORTANCE


def backfill_importance(db_path: str, *, apply: bool = False) -> dict:
    """Set the derived importance on rows indexed before #449.

    ``_sync`` re-derives only notes whose mtime changed, so existing rows keep
    the old default 5 until this runs. Scans every non-session row (session
    scores are never touched), re-parses its file and returns ``applied``,
    ``scanned``, ``changed``, ``by_value`` and ``from_to`` (counts of changed
    rows) and ``unreadable`` (files missing or without frontmatter, skipped).
    Dry run by default. ``apply=True`` writes in one transaction, each UPDATE
    guarded by the value read, so a row re-indexed meanwhile is left alone;
    ``updated`` counts the rows written. No backup is taken: only the
    importance column changes and ``from_to`` names every change.

    Raises FileNotFoundError when *db_path* does not exist (never creates one).
    """
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"no index DB at {db_path}")
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT path, importance FROM notes WHERE type != 'claude-session'"
        ).fetchall()
        changes = []
        by_value = defaultdict(int)
        from_to = defaultdict(int)
        unreadable = 0
        for path, current in rows:
            parsed = _parse_note(path)
            if parsed is None:
                unreadable += 1
                continue
            new = _derive_importance(parsed, current)
            if new != current:
                changes.append((new, path, current))
                by_value[str(new)] += 1
                from_to[f"{current}->{new}"] += 1
        result = {"applied": apply, "scanned": len(rows), "changed": len(changes),
                  "by_value": dict(by_value), "from_to": dict(from_to),
                  "unreadable": unreadable}
        if apply:
            try:
                conn.execute("BEGIN IMMEDIATE")
                updated = 0
                for change in changes:
                    updated += conn.execute(
                        "UPDATE notes SET importance=? WHERE path=? AND importance=?",
                        change,
                    ).rowcount
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            result["updated"] = updated
        return result
    finally:
        conn.close()


def _prior_tokens_for(conn: sqlite3.Connection, note_path: str) -> set[str]:
    """Return the full token set of the note's currently-stored content.

    Re-tokenises title+tags+body (the same inputs _upsert_note uses for the
    new document) so the set is symmetric with ``new_terms`` during a
    reindex. Reading the stored ``tfidf_vector`` would be wrong here — it
    is truncated to top-K=50, and any common-but-low-IDF term outside that
    cutoff would be incremented on every reindex without ever being
    decremented, drifting ``term_df.df`` upward. Returns an empty set if
    the note does not exist.
    """
    row = conn.execute(
        "SELECT title, body, tags FROM notes WHERE path = ?", (note_path,)
    ).fetchone()
    if not row:
        return set()
    full_text = " ".join([row["title"] or "", row["tags"] or "", row["body"] or ""])
    return set(_tokenize_for_tfidf(full_text))


def _upsert_note(conn: sqlite3.Connection, rel_path: str, parsed: dict, mtime: float, size: int) -> None:
    """Insert or replace a note + FTS row + maintain term_df + tfidf_vector.

    For contentless FTS5 (content=''), removal requires the special
    'delete' command with the old column values — regular DELETE FROM is
    rejected. We fetch the prior title/body/tags + rowid here so that on
    update we can issue the delete before inserting the new FTS row,
    keeping the FTS index from accumulating orphan entries across rewrites.
    """
    row = conn.execute(
        "SELECT rowid, title, body, tags, importance FROM notes WHERE path = ?",
        (rel_path,),
    ).fetchone()
    existing_importance = row["importance"] if row else None
    is_new = row is None

    # --- TF-IDF maintenance (before the DELETE so _prior_tokens_for can read
    # the old body). ---
    old_terms = _prior_tokens_for(conn, rel_path)

    full_text = " ".join([
        parsed.get("title", "") or "",
        parsed.get("tags", "") or "",
        parsed.get("body", "") or "",
    ])
    tokens = _tokenize_for_tfidf(full_text)
    new_terms = set(tokens)

    # Apply df diff BEFORE computing this note's TF-IDF so its own term
    # contribution is included in the IDF denominator.
    _update_term_df(conn, old_terms=old_terms, new_terms=new_terms)

    total_docs = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    if is_new:
        total_docs += 1  # this note is about to be inserted
    # Fetch df only for this note's own terms (O(note tokens), not O(vault)).
    # _compute_tfidf_vector reads term_df only for terms present in `tokens`.
    term_df: dict[str, int] = {}
    unique_terms = list(new_terms)
    for i in range(0, len(unique_terms), 900):
        chunk = unique_terms[i:i + 900]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT term, df FROM term_df WHERE term IN ({placeholders})",
            chunk,
        ).fetchall()
        term_df.update(dict(rows))
    tfidf_vec = _compute_tfidf_vector(tokens, term_df, total_docs, top_k=50)
    tfidf_json = json.dumps(tfidf_vec, separators=(",", ":")) if tfidf_vec else None

    if not is_new:
        # Remove the old FTS row before the notes DELETE so the notes_fts
        # index doesn't accumulate orphan entries on every rewrite.
        # Contentless FTS5 only accepts the special 'delete' command with
        # the prior column values (SQLite docs: Inserting new rows into
        # an external-content table with content='').
        conn.execute(
            "INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) "
            "VALUES('delete', ?, ?, ?, ?)",
            (row["rowid"], row["title"] or "", row["body"] or "", row["tags"] or ""),
        )
        conn.execute("DELETE FROM notes WHERE path = ?", (rel_path,))

    conn.execute(
        "INSERT INTO notes (path, type, date, project, title, source_session, "
        "source_note, tags, status, mtime, size, body, importance, tfidf_vector) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            rel_path,
            parsed.get("type", "unknown"),
            parsed.get("date"),
            parsed.get("project"),
            parsed.get("title", ""),
            parsed.get("source_session"),
            parsed.get("source_note"),
            parsed.get("tags", ""),
            parsed.get("status"),
            mtime,
            size,
            parsed.get("body", ""),
            _derive_importance(parsed, existing_importance),
            tfidf_json,
        ),
    )

    # Get the rowid for FTS insert
    rowid = conn.execute(
        "SELECT rowid FROM notes WHERE path = ?", (rel_path,)
    ).fetchone()["rowid"]
    conn.execute(
        "INSERT INTO notes_fts (rowid, title, body, tags) VALUES (?, ?, ?, ?)",
        (
            rowid,
            parsed.get("title", ""),
            parsed.get("body", ""),
            parsed.get("tags", ""),
        ),
    )


def _recompute_all_tfidf_vectors(conn: sqlite3.Connection) -> None:
    """Recompute every note's tfidf_vector with the final corpus N and df.

    Used as a second pass after a bulk insert so that vectors are independent
    of insertion order (early notes otherwise persist insertion-time IDF).
    Fetches term_df once (amortised over all notes) rather than per note.
    """
    total_docs = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    term_df = dict(conn.execute("SELECT term, df FROM term_df").fetchall())
    rows = conn.execute(
        "SELECT path, title, tags, body FROM notes"
    ).fetchall()
    for path, title, tags, body in rows:
        tokens = _tokenize_for_tfidf(
            " ".join([title or "", tags or "", body or ""])
        )
        vec = _compute_tfidf_vector(tokens, term_df, total_docs, top_k=50)
        vec_json = json.dumps(vec, separators=(",", ":")) if vec else None
        conn.execute(
            "UPDATE notes SET tfidf_vector = ? WHERE path = ?",
            (vec_json, path),
        )


def _backfill_missing_tfidf_vectors(conn: sqlite3.Connection) -> int:
    """Compute and store tfidf_vector for every note that currently has NULL.

    Targets only rows missing a vector (``tfidf_vector IS NULL``), leaving all
    existing non-NULL vectors untouched.  This is a READ-ONLY operation on
    ``term_df`` — it never increments or decrements document-frequency counts.

    Tokenization source matches ``_upsert_note`` exactly:
    ``" ".join([title, tags, body])`` — title first, then tags, then body.

    ``total_docs`` is the current corpus count (``SELECT COUNT(*) FROM notes``)
    without the ``+1`` adjustment that ``_upsert_note`` applies for a brand-new
    row, because the rows being backfilled already exist in the table.

    Returns the count of rows that received a non-NULL vector (rows whose
    content tokenises to empty are correctly left NULL and are not counted).
    """
    # These corpus stats are read at the current transaction boundary (i.e. after
    # Step-3 prune/theme-repair in rebuild_index). This is correct because Step 3
    # does NOT delete notes rows. A future change that deletes notes earlier in
    # the same transaction must keep this backfill as the last note-count-affecting
    # step, or recompute total_docs/term_df after that deletion.
    total_docs = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    term_df = dict(conn.execute("SELECT term, df FROM term_df").fetchall())

    rows = conn.execute(
        "SELECT path, title, tags, body FROM notes WHERE tfidf_vector IS NULL"
    ).fetchall()

    backfilled = 0
    for path, title, tags, body in rows:
        tokens = _tokenize_for_tfidf(
            " ".join([title or "", tags or "", body or ""])
        )
        vec = _compute_tfidf_vector(tokens, term_df, total_docs, top_k=50)
        vec_json = json.dumps(vec, separators=(",", ":")) if vec else None
        conn.execute(
            "UPDATE notes SET tfidf_vector = ? WHERE path = ?",
            (vec_json, path),
        )
        if vec_json is not None:
            backfilled += 1

    return backfilled


def _delete_note(conn: sqlite3.Connection, rel_path: str) -> None:
    """Remove a note + FTS row + term_df contribution + theme memberships.

    Also reverses the note's contribution to any theme centroid it was a
    member of, so that `themes.note_count` and the running-average
    centroid stay consistent with the surviving `theme_members` rows.
    If the note was the theme's last member, the theme is dropped.

    For contentless FTS5, we issue the special 'delete' command with the
    prior column values before DROPping the notes row, so the FTS index
    doesn't accumulate orphan entries across the vault's lifetime.
    """
    old_terms = _prior_tokens_for(conn, rel_path)

    # Fetch the note's tfidf_vector AND FTS payload BEFORE deletion —
    # needed for both centroid unfolding and the FTS special delete.
    note_vec: dict[str, float] = {}
    vec_row = conn.execute(
        "SELECT rowid, title, body, tags, tfidf_vector FROM notes WHERE path = ?",
        (rel_path,),
    ).fetchone()
    if vec_row and vec_row["tfidf_vector"]:
        try:
            note_vec = json.loads(vec_row["tfidf_vector"]) or {}
        except json.JSONDecodeError:
            note_vec = {}

    # Update each theme the note was a member of. Walk the memberships
    # before deleting them so we know which themes to touch.
    memberships = conn.execute(
        "SELECT theme_id FROM theme_members WHERE note_path = ?", (rel_path,)
    ).fetchall()
    today = date.today().isoformat()
    for m in memberships:
        theme_id = m["theme_id"]
        theme_row = conn.execute(
            "SELECT centroid, note_count FROM themes WHERE id = ?", (theme_id,)
        ).fetchone()
        if not theme_row:
            continue
        count = theme_row["note_count"] or 0
        if count <= 1:
            # Last member — drop the theme entirely rather than leave it
            # with count=0 and a stale centroid. Cascade-delete any stray
            # theme_members rows pointing at this theme_id as defense-in-
            # depth (count=1 should mean only one member, but any earlier
            # invariant violation shouldn't leave zombie rows behind).
            conn.execute(
                "DELETE FROM theme_members WHERE theme_id = ?", (theme_id,)
            )
            conn.execute("DELETE FROM themes WHERE id = ?", (theme_id,))
            continue
        try:
            centroid = json.loads(theme_row["centroid"]) if theme_row["centroid"] else {}
        except json.JSONDecodeError:
            centroid = {}
        new_count = count - 1
        new_centroid = _reverse_fold_centroid(centroid, note_vec, count)
        conn.execute(
            "UPDATE themes "
            "SET centroid = ?, note_count = ?, updated_date = ? "
            "WHERE id = ?",
            (json.dumps(new_centroid, separators=(",", ":")),
             new_count, today, theme_id),
        )

    # Remove the FTS row before the notes DELETE. Contentless FTS5 rejects
    # DELETE FROM; the special 'delete' command with the prior column
    # values is the only supported removal path.
    if vec_row is not None:
        conn.execute(
            "INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) "
            "VALUES('delete', ?, ?, ?, ?)",
            (
                vec_row["rowid"],
                vec_row["title"] or "",
                vec_row["body"] or "",
                vec_row["tags"] or "",
            ),
        )
    conn.execute("DELETE FROM notes WHERE path = ?", (rel_path,))
    conn.execute("DELETE FROM theme_members WHERE note_path = ?", (rel_path,))
    if old_terms:
        _update_term_df(conn, old_terms=old_terms, new_terms=set())


# Cap on how many entries `_sync` puts in `stats["malformed_files"]` and in
# `stats["unreadable_dir_names"]` per pass (each list capped on its own), so a
# pathological vault can't balloon the returned dict. Module-level so tests
# import it instead of hardcoding the value. The `malformed` and
# `unreadable_dirs` counts are always the true, uncapped totals.
_MALFORMED_FILES_CAP = 20

# Note types written into indexed folders that are not knowledge: the LLM
# wiki's own index and log files (#383), and the generated retro lesson notes
# (#471), which only regroup retro items already indexed. _sync and index_note
# skip them, and remove a row whose note changed to one of these types.
_UNINDEXED_TYPES = frozenset({"claude-wiki-index", "claude-lesson"})

# Cap on the length of a filename recorded in `stats["malformed_files"]`.
# 120 chars is generous headroom over any realistic vault filename.
_MALFORMED_FILENAME_CAP = 120

# Allowlist, not denylist, for `_sanitize_report_filename` below: vault
# filenames are `YYYY-MM-DD-slug-hash.md` by construction (see
# note_writer.py), so restricting to this set costs nothing for real names.
# str.isprintable() previously let every printable character through --
# backticks included -- and skills/vault-reindex/SKILL.md renders the
# sanitized value into a markdown bullet inside backticks (`` `<file>` ``);
# a filename containing its own backtick breaks out of that span and
# reaches the model's context as un-delimited, potentially
# instruction-shaped text.
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\- ]")

# Stable-prefix classifiers for `_classify_parse_failure` below. Matched via
# `str.startswith`, never by slicing at the first ':' -- the embedded
# excerpt in the "no closing fence" reason can itself contain colons.
_UNREADABLE_PREFIX = "unreadable file:"
_NO_OPENING_FENCE_PREFIX = "malformed frontmatter (file does not open"
_NO_CLOSING_FENCE_PREFIX = "malformed or missing frontmatter (no closing"
_TOO_LONG_PREFIX = "frontmatter exceeds"


def _classify_parse_failure(reason: str | None) -> str:
    """Map a `_parse_note_detailed` failure reason to a stable, content-free
    classifier for `_sync`'s aggregated `malformed_files` report.

    `_parse_note_detailed`'s raw reason can embed up to 60 characters of the
    note's own text (`split_frontmatter`'s "no closing '---'; stopped at a
    line that is not frontmatter: '<excerpt>'"). Vault notes are
    user/LLM-authored content -- a secret or injection string sitting in a
    malformed frontmatter region would otherwise be echoed verbatim into
    `/vault-reindex` output, the model's context, and the session
    transcript. This function is the ONLY thing that may see the raw
    reason on the way into that aggregated report; `_parse_note_detailed`'s
    own return value is untouched and stays available to direct callers
    for debugging.

    Falls back to "unknown" for any reason string that doesn't match a
    known prefix (including ``None``) rather than raising -- a future
    change to `split_frontmatter`'s wording must not crash the sync loop.
    """
    if reason is None:
        return "unknown"
    if reason.startswith(_UNREADABLE_PREFIX):
        return "unreadable"
    if reason.startswith(_NO_OPENING_FENCE_PREFIX):
        return "no_opening_fence"
    if reason.startswith(_NO_CLOSING_FENCE_PREFIX):
        return "no_closing_fence"
    if reason.startswith(_TOO_LONG_PREFIX):
        return "frontmatter_too_long"
    return "unknown"


def _sanitize_report_filename(name: str) -> str:
    """Replace every character outside `_SAFE_FILENAME_RE`'s allowlist, then
    cap length, before a path component enters `_sync`'s report.

    A filename is attacker-influenced content (filenames may legally
    contain newlines, backticks, and other arbitrary characters on most
    filesystems), and this value flows into `/vault-reindex` output, the
    model's context, and the session transcript. This used to strip via
    `str.isprintable()`, which only excludes Unicode Other/Separator
    categories -- every printable character survived, including backticks
    that break out of the backtick span the value is rendered into
    (see `_SAFE_FILENAME_RE`'s comment). Substituting the replacement
    character rather than deleting keeps the name recognisable enough to
    act on, and -- unlike deletion -- can never turn a non-empty name into
    an empty one; the `or "<unnamed>"` fallback below exists only for a
    genuinely empty ``name``.
    """
    cleaned = _SAFE_FILENAME_RE.sub("�", name)[:_MALFORMED_FILENAME_CAP]
    return cleaned or "<unnamed>"


def _record_malformed(stats: dict, path: Path, classifier: str) -> None:
    """Count a file that failed to stat or parse.

    Never pass the raw parse `reason` as ``classifier``: it can embed up to 60
    chars of the note's own content (see `_classify_parse_failure`). Only a
    stable classifier and a sanitized, capped basename enter the report.
    """
    stats["malformed"] += 1
    stats["skipped"] += 1
    if len(stats["malformed_files"]) < _MALFORMED_FILES_CAP:
        stats["malformed_files"].append(
            {"file": _sanitize_report_filename(path.name), "reason": classifier}
        )


def _list_md_files(root: Path) -> tuple[list[Path], list[Path]]:
    """List Markdown paths under ``root`` and the paths that could not be inspected.

    Returns ``(md_files, unreadable)``. Replaces ``Path.rglob``, which silently
    skips a directory it cannot read, so ``_sync`` deleted every row under it
    (#402). Hand-rolled on ``os.scandir`` rather than ``os.walk``, because
    ``os.walk`` treats a subdirectory as a file when ``entry.is_dir()`` raises
    and never reports it. A root that is gone (not found) returns nothing, so
    its rows are still deleted; any other error marks the path unreadable and
    ``_sync`` keeps the rows under it. Symlinked directories are not followed
    and ``_rejected/`` is never descended, as with the old ``rglob`` listing.
    """
    try:
        mode = os.stat(root).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return [], []
    except OSError:
        return [], [root]
    if not stat.S_ISDIR(mode):
        return [], []

    md_files = []
    unreadable = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except (FileNotFoundError, NotADirectoryError):
            if directory == root:
                # The root existed at stat time but its scan could not finish.
                unreadable.append(directory)
            continue
        except OSError:
            unreadable.append(directory)
            continue

        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                unreadable.append(Path(entry.path))
                continue
            if is_dir:
                if entry.name != "_rejected":  # #425: keep rejected captures out of search.
                    pending.append(Path(entry.path))
            elif entry.name.endswith(".md"):
                md_files.append(Path(entry.path))

    return sorted(md_files, key=str), unreadable


def mtime_unchanged(file_mtime: float, indexed_mtime: float) -> bool:
    """True when a note's on-disk mtime matches its indexed one.

    The one comparison that decides an indexed row is still current: _sync
    skips re-parsing on it, and obsidian_utils' bulk scans skip a metadata
    read on it (#447). Shared so the two cannot drift apart. The tolerance
    absorbs float round-tripping through SQLite's REAL column.
    """
    return abs(file_mtime - indexed_mtime) < 0.001


def _sync(conn: sqlite3.Connection, vault_path: str, folders: list[str]) -> dict:
    """Index new or changed notes and remove rows for deleted notes.

    Each listed file counts once toward ``inserted``, ``unchanged`` (matching
    mtime), ``malformed``, or ``excluded`` (a type in ``_UNINDEXED_TYPES``).
    ``skipped`` is the sum of ``unchanged`` and ``malformed``. Files that fail
    to stat, read, or parse keep their last indexed content. ``malformed_files``
    reports up to 20 sanitized basenames and reasons, including ``unreadable``
    for a file that vanished between listing and stat.

    An incomplete directory listing preserves indexed notes and their theme
    memberships under that path, except for captures under ``_rejected``.
    A missing root still allows deletion. ``unreadable_dirs`` counts distinct
    paths that could not be inspected. ``unreadable_dir_names`` gives up to
    20 sanitized vault-relative paths. Both failure counts are uncapped.

    Wraps the entire pass in BEGIN IMMEDIATE + commit/rollback so a mid-
    loop failure doesn't leave a half-applied transaction attached to
    the connection (which would poison subsequent callers).
    """
    vault = Path(vault_path)
    stats = {
        "inserted": 0,
        "skipped": 0,
        "unchanged": 0,
        "malformed": 0,
        "malformed_files": [],
        "unreadable_dir_names": [],
        "excluded": 0,
        "deleted": 0,
        "recomputed": 0,
        "by_type": {},
    }

    # Collect all .md files in target folders (keyed by absolute path)
    disk_files: dict[str, Path] = {}  # abs_path_str -> Path object
    scanned_roots = list(dict.fromkeys(vault / folder for folder in folders))
    unreadable_paths: set[Path] = set()
    for root in scanned_roots:
        md_files, unreadable = _list_md_files(root)
        disk_files.update((str(path), path) for path in md_files)
        unreadable_paths.update(unreadable)

    unreadable_dirs = sorted(unreadable_paths, key=str)
    stats["unreadable_dirs"] = len(unreadable_dirs)
    for directory in unreadable_dirs[:_MALFORMED_FILES_CAP]:
        if _is_under(directory, vault):
            parts = directory.relative_to(vault).parts or (".",)
        else:
            parts = (directory.name,)
        name = "/".join(_sanitize_report_filename(part) for part in parts)
        stats["unreadable_dir_names"].append(name)

    # Get indexed files
    indexed = {
        row["path"]: row["mtime"]
        for row in conn.execute("SELECT path, mtime FROM notes").fetchall()
    }

    conn.execute("BEGIN IMMEDIATE")
    try:
        for abs_path_str in indexed:
            if abs_path_str in disk_files:
                continue
            indexed_path = Path(abs_path_str)
            # _is_under (Path.is_relative_to), never str.startswith: sibling
            # folders with a shared prefix ('claude-sessions-archive' vs
            # 'claude-sessions') must not count as nested.
            relative_paths = [
                indexed_path.relative_to(root)
                for root in scanned_roots if _is_under(indexed_path, root)
            ]
            if not relative_paths:
                continue
            rejected = any("_rejected" in path.parts for path in relative_paths)
            if not rejected and any(_is_under(indexed_path, directory) for directory in unreadable_dirs):
                continue
            # A relocation can finish between the listing and the indexed-path
            # snapshot. Rejected captures are deliberately absent from the listing.
            if os.path.exists(abs_path_str) and not rejected:
                continue
            _delete_note(conn, abs_path_str)
            stats["deleted"] += 1

        # Insert/update files
        for abs_path_str, abs_path in disk_files.items():
            try:
                st = abs_path.stat()
            except OSError:
                _record_malformed(stats, abs_path, "unreadable")
                continue
            file_mtime = st.st_mtime
            file_size = st.st_size

            # Skip if mtime unchanged (see mtime_unchanged)
            if abs_path_str in indexed and mtime_unchanged(file_mtime, indexed[abs_path_str]):
                stats["unchanged"] += 1
                stats["skipped"] += 1
                continue

            parsed, reason = _parse_note_detailed(str(abs_path))
            if parsed is None:
                _record_malformed(stats, abs_path, _classify_parse_failure(reason))
                continue

            if parsed.get("type") in _UNINDEXED_TYPES:
                # Never inserted, so the mtime short-circuit never applies and
                # the file is re-parsed each sync: a handful of small files.
                stats["excluded"] += 1
                if abs_path_str in indexed:
                    _delete_note(conn, abs_path_str)
                    stats["deleted"] += 1
                continue

            _upsert_note(conn, abs_path_str, parsed, file_mtime, file_size)
            note_type = parsed.get("type", "unknown")
            stats["by_type"][note_type] = stats["by_type"].get(note_type, 0) + 1
            stats["inserted"] += 1

        total_after = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        # Recompute only when a single sync churns STRICTLY MORE than this
        # fraction of the final corpus — via inserts OR deletions. Both perturb
        # N and df: deletions decrement df (see _delete_note -> _update_term_df)
        # and shrink N, staling survivors' IDF (#235 / G-002). stats["inserted"]
        # already counts re-indexed updates, which also move df. At or below the
        # fraction we skip the recompute by design: survivors keep their
        # pre-churn IDF (bounded staleness), correctable via `/vault-reindex`.
        # The `>` (not `>=`) is load-bearing — exactly-half must NOT fire.
        changed = stats["inserted"] + stats["deleted"]
        if (
            total_after > 0
            and changed > total_after * _BULK_RECOMPUTE_MIN_FRACTION
        ):
            _recompute_all_tfidf_vectors(conn)
            stats["recomputed"] = total_after

        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    return stats


def _report_unreadable_dirs(stats: dict) -> None:
    if stats["unreadable_dirs"]:
        names = ", ".join(stats["unreadable_dir_names"])
        print(f"[vault-index] {stats['unreadable_dirs']} folder(s) could not be read: {names}",
              file=sys.stderr)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# SQLite's primary result codes for a damaged file: SQLITE_CORRUPT, SQLITE_NOTADB.
_DAMAGED_INDEX_CODES = (11, 26)
# Damaged index files kept beside the index; older ones are deleted (#587).
DAMAGED_INDEX_KEEP = 3


class _UnusableSchemaError(sqlite3.DatabaseError):
    """The notes table still has no body column after a schema rebuild."""


def _is_damaged_index(exc: sqlite3.DatabaseError) -> bool:
    """True when SQLite says the file itself is corrupt or not a database.

    Python gives SQLite's code from 3.11 on. Before that the class tells them
    apart: damage is a plain DatabaseError, with many different messages, while
    a lock, a disk error, a full disk or a file that cannot be opened is an
    OperationalError and a broken constraint is an IntegrityError.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in _DAMAGED_INDEX_CODES  # the low byte is the primary code
    return type(exc) is sqlite3.DatabaseError


_WAY_OUT = (
    "Try again. If it keeps failing and the disk is healthy: for the default index only, "
    "/vault-reindex --full rebuilds it, but clears its usage history, themes and Timeline "
    "lines. It does not touch any other index file.")


def _describe_error(exc: sqlite3.Error) -> str:
    """The error's kind and code, never SQLite's text: that can quote a note."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return type(exc).__name__
    return f"{type(exc).__name__}, {getattr(exc, 'sqlite_errorname', 'SQLite code')} {code}"


def _safe_error(exc: sqlite3.Error, db_path: str) -> sqlite3.Error:
    """An error of the same kind and code that callers can print and log."""
    safe = type(exc)(f"{_describe_error(exc)} in the vault index {db_path}. {_WAY_OUT}")
    for name in ("sqlite_errorcode", "sqlite_errorname"):
        if hasattr(exc, name):
            setattr(safe, name, getattr(exc, name))
    return safe


def _file_id(path: str) -> tuple[int, int] | None:
    """Which file is at *path* now, or None when there is none."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _set_index_aside(db_path: str, damaged_id: tuple[int, int] | None) -> str:
    """Rename the index and its WAL files to ``<db>.corrupt-<UTC time>``.

    *damaged_id* is the _file_id of the index that failed. When another file
    is there now, a second process has already replaced it, and OSError is
    raised so its new index is not moved. A lock on the folder keeps two
    processes from moving files at the same time.
    """
    folder = os.open(os.path.dirname(db_path) or ".", os.O_RDONLY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if damaged_id is None or _file_id(db_path) != damaged_id:
            raise OSError("another process has replaced it")
        return _move_index_files(db_path)
    finally:
        os.close(folder)  # also drops the lock


def _move_index_files(db_path: str) -> str:
    """Rename the index and its WAL files; returns the index's new path.

    The files hold note text, so each gets mode 0600. The index itself moves
    last: moved first, a new index could start beside the old WAL. When a step
    fails, the files already moved go back and the OSError is raised: nothing
    is deleted. Afterwards only the newest DAMAGED_INDEX_KEEP sets stay.
    """
    kept = f"{db_path}.corrupt-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}"
    if os.path.lexists(kept):
        raise FileExistsError(f"{kept} exists")
    moved = []
    try:
        for suffix in ("-wal", "-shm", ""):
            try:
                os.chmod(db_path + suffix, 0o600)
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            os.rename(db_path + suffix, kept + suffix)
            moved.append(suffix)
    except OSError:
        for suffix in moved:
            try:
                # Unlike a rename, a link never replaces a file another session has made.
                os.link(kept + suffix, db_path + suffix)
                os.remove(kept + suffix)
            except OSError as exc:
                print(f"[vault-index] could not move {kept + suffix} back: {exc}", file=sys.stderr)
        raise

    # A session that opened the old index during the moves made new WAL files
    # under the old names. With no new index there yet, they belong to the old one.
    for suffix in ("-wal", "-shm"):
        try:
            if os.path.exists(db_path + suffix) and not os.path.exists(db_path):
                os.chmod(db_path + suffix, 0o600)
                os.rename(db_path + suffix, f"{kept}-late{suffix}")
        except OSError as exc:
            print(f"[vault-index] could not move {db_path + suffix}: {exc}", file=sys.stderr)
    _prune_damaged_sets(db_path, kept)
    return kept


def _prune_damaged_sets(db_path: str, kept: str) -> None:
    """Delete damaged sets past the newest DAMAGED_INDEX_KEEP, never *kept*."""
    folder, name = os.path.split(db_path)
    # A process that stopped part-way leaves a set without its index file.
    pattern = re.compile("(" + re.escape(name) + r"\.corrupt-\d{8}T\d{12}Z)(?:(?:-late)?-(?:wal|shm))?")
    try:
        found = [match for match in map(pattern.fullmatch, os.listdir(folder or ".")) if match]
    except OSError as exc:
        print(f"[vault-index] could not list old damaged indexes: {exc}", file=sys.stderr)
        return
    # *kept* is the newest even when the clock went back and its name sorts first.
    others = sorted({match[1] for match in found} - {os.path.basename(kept)}, reverse=True)
    old = set(others[DAMAGED_INDEX_KEEP - 1:])
    for match in found:
        if match[1] in old:
            try:
                os.remove(os.path.join(folder, match[0]))
            except OSError as exc:
                print(f"[vault-index] could not delete an old damaged index: {exc}", file=sys.stderr)


def ensure_index(vault_path: str, folders: list[str], db_path: str | None = None) -> str:
    """Create or update the vault index. Returns the DB path.

    Rebuilds the index only when SQLite reports the file as damaged, or when
    a schema rebuild leaves it unusable. The old file is set aside first (see
    _set_index_aside). Any other sqlite3.DatabaseError (a lock, a disk error,
    a full disk) is raised and the index is kept (#587). A raised error has
    SQLite's class and code but not its text (_safe_error). After the sync, trims
    access_log when a note has more than ACCESS_LOG_KEEP_PER_NOTE rows
    (#448); a GC failure is reported and never treated as corruption.
    """
    if db_path is None:
        db_path = _default_db_path()
    schema_removed = False
    error = None

    # Ensure parent directory exists
    os.makedirs(os.path.dirname(db_path), exist_ok=True)

    index_id = _file_id(db_path)
    try:
        conn = _connect(db_path)
        try:
            _init_schema(conn)
            _ensure_access_log_indexes(conn)
            if _needs_importance_migration(conn):
                _add_importance_column(conn)
            if _needs_tfidf_vector_migration(conn):
                _add_tfidf_vector_column(conn)
            _ensure_theme_indexes(conn)
            if _needs_body_migration(conn):
                print(f"[vault-index] Missing body column; rebuilding {db_path}",
                      file=sys.stderr)
                conn.close()
                for suffix in ("", "-wal", "-shm"):
                    try:
                        os.remove(db_path + suffix)
                    except OSError as exc:
                        if suffix == "":
                            print(f"[vault-index] Failed to remove {db_path}: {exc}",
                                  file=sys.stderr)
                schema_removed = not os.path.exists(db_path)
                conn = _connect(db_path)
                index_id = _file_id(db_path)
                _init_schema(conn)
                _ensure_access_log_indexes(conn)
                if _needs_importance_migration(conn):
                    _add_importance_column(conn)
                if _needs_tfidf_vector_migration(conn):
                    _add_tfidf_vector_column(conn)
                _ensure_theme_indexes(conn)
                if _needs_body_migration(conn):
                    raise _UnusableSchemaError("body column missing after rebuild")
            stats = _sync(conn, vault_path, folders)
            _report_unreadable_dirs(stats)
            _gc_access_log_if_needed(conn)
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        error = _safe_error(exc, db_path)
        what = _describe_error(exc)
        damaged = isinstance(exc, _UnusableSchemaError) or _is_damaged_index(exc)

    # Handled after the except block: raised inside it, a later error would carry
    # SQLite's first one, and its text, into every traceback.
    if error is not None:
        if not damaged:
            # The error says nothing about damage: a rebuild would lose data.
            outcome = ("old index already removed for a schema rebuild, which did not finish"
                       if schema_removed else "index kept, not rebuilt")
            print(f"[vault-index] {what}; {outcome}: {db_path}", file=sys.stderr)
            raise error
        try:
            kept = _set_index_aside(db_path, index_id)
        except OSError as move_exc:
            print(f"[vault-index] Damaged index ({what}) could not be set aside ({move_exc}); "
                  f"index kept, not rebuilt: {db_path}", file=sys.stderr)
            raise error from move_exc
        print(f"[vault-index] Damaged index ({what}) kept as {kept}; rebuilding {db_path}",
              file=sys.stderr)
        error = None
        try:
            conn = _connect(db_path)
            try:
                _init_schema(conn)
                _ensure_access_log_indexes(conn)
                if _needs_importance_migration(conn):
                    _add_importance_column(conn)
                if _needs_tfidf_vector_migration(conn):
                    _add_tfidf_vector_column(conn)
                _ensure_theme_indexes(conn)
                stats = _sync(conn, vault_path, folders)
                _report_unreadable_dirs(stats)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            error = _safe_error(exc, db_path)
            what = _describe_error(exc)
        if error is not None:
            print(f"[vault-index] {what}; index not rebuilt, damaged index kept as {kept}",
                  file=sys.stderr)
            raise error
        print(f"[vault-index] index rebuilt: {db_path}", file=sys.stderr)

    # Set permissions
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass

    return db_path


# Per-process cache keyed by snapshot path → resolved parent path (or None).
# Not invalidated on re-index — snapshot frontmatter changes take effect next
# process lifetime. Cleared when the process exits; intentionally not persisted.
_PARENT_CACHE: dict[str, str | None] = {}


def _parent_session_for_snapshot(note_path: str, db_path: str) -> str | None:
    """Return the absolute path of the parent session note for a snapshot,
    or None if the input isn't a snapshot or the parent can't be resolved.

    Strategy:
      1. Check per-process cache.
      2. Query notes table for the row; if type != 'claude-snapshot', return None.
      3. Read the snapshot file's frontmatter source_session_note wikilink;
         resolve to <sessions_folder>/<stem>.md. If the file exists, cache
         and return it. If not, cache None and return None.

    Swallows sqlite3.Error; propagates RuntimeError from the #192 pollution
    guard — logging is observability, not a blocker.

    Cache entries are NOT invalidated when a snapshot is re-indexed; a
    corrected ``source_session_note`` won't take effect until the next process
    restart. This is a deliberate tradeoff — rename-after-first-access is rare
    and invalidation complexity outweighs the benefit.
    """
    if note_path in _PARENT_CACHE:
        return _PARENT_CACHE[note_path]
    resolved: str | None = None
    try:
        conn = _connect(db_path)  # guard RuntimeError propagates; sqlite3.Error degrades as before
    except sqlite3.Error as exc:
        print(f"[vault-index] parent-resolve DB error for {note_path!r}: {exc}",
              file=sys.stderr)
        return None
    try:
        try:
            row = conn.execute(
                "SELECT type FROM notes WHERE path = ?", (note_path,),
            ).fetchone()
            if not row:
                # Not indexed yet — don't cache; retry on next call.
                return None
            if row[0] != "claude-snapshot":
                _PARENT_CACHE[note_path] = None
                return None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # Transient DB errors (locked, busy, corrupt-for-one-tx) — don't poison
        # the cache; next call retries.
        print(f"[vault-index] parent-resolve DB error for {note_path!r}: {exc}",
              file=sys.stderr)
        return None

    try:
        # Extract source_session_note from the snapshot's frontmatter.
        with open(note_path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(2048)
    except OSError as exc:
        # File gone / unreadable — permanent miss for this process lifetime.
        print(f"[vault-index] parent-resolve read error for {note_path!r}: {exc}",
              file=sys.stderr)
        _PARENT_CACHE[note_path] = None
        return None

    # Accept double-quoted, single-quoted, AND unquoted wikilink values —
    # YAML frontmatter allows all three and hand-edits may use any. Copilot
    # PR #43 finding: stricter `"?...` regex silently failed on single-quoted
    # values and poisoned the cache with None.
    m = re.search(r"^source_session_note:\s*['\"]?\[\[([^\]'\"]+)\]\]['\"]?",
                  head, re.MULTILINE)
    if not m:
        _PARENT_CACHE[note_path] = None
        return None
    parent_stem = m.group(1)
    parent_path = os.path.join(os.path.dirname(note_path), f"{parent_stem}.md")
    if os.path.isfile(parent_path):
        resolved = parent_path

    _PARENT_CACHE[note_path] = resolved
    return resolved


def log_access(db_path: str, note_path: str, context_type: str, project: str | None = None) -> None:
    """Insert an access-log row for note_path, cascading to parent session
    if note_path is a snapshot.

    The cascade runs in the same connection under a single executemany, so
    either both rows land or neither does. Broken snapshot backlinks are
    tolerated — the parent is simply skipped, the snapshot is still logged.
    """
    paths = [note_path]
    parent = _parent_session_for_snapshot(note_path, db_path)
    if parent:
        paths.append(parent)

    try:
        conn = _connect(db_path)  # guard RuntimeError propagates; sqlite3.Error degrades as before
    except sqlite3.Error as exc:
        print(f"[vault-index] log_access failed for {note_path!r}: {exc}", file=sys.stderr)
        return
    try:
        now = time.time()
        conn.executemany(
            "INSERT INTO access_log (note_path, timestamp, context_type, project) "
            "VALUES (?, ?, ?, ?)",
            [(p, now, context_type, project) for p in paths],
        )
        conn.commit()
    except sqlite3.Error as exc:
        print(f"[vault-index] log_access failed for {note_path!r}: {exc}", file=sys.stderr)
    finally:
        conn.close()


def _batch_log_access(
    conn: sqlite3.Connection,
    note_paths: list[str],
    context_type: str,
    project: str | None | list[str | None] = None,
) -> None:
    """Insert N access-log rows on an existing connection in one round-trip.

    ``project`` may be a single value applied to every row, or a list of the
    same length as ``note_paths`` to preserve per-row project attribution.
    Reuses the caller's connection (no new connect/close) and commits once
    via executemany. Swallows exceptions but logs to stderr — access logging
    is observability, not a blocker.
    """
    if not note_paths:
        return
    try:
        if isinstance(project, list):
            if len(project) != len(note_paths):
                raise ValueError(
                    f"_batch_log_access: project list length "
                    f"{len(project)} != note_paths length {len(note_paths)}"
                )
            projects = project
        else:
            projects = [project] * len(note_paths)
        now = time.time()
        conn.executemany(
            "INSERT INTO access_log (note_path, timestamp, context_type, project) "
            "VALUES (?, ?, ?, ?)",
            [
                (p, now, context_type, proj)
                for p, proj in zip(note_paths, projects)
            ],
        )
        conn.commit()
    except Exception as exc:
        print(f"[vault-index] _batch_log_access failed for "
              f"{len(note_paths)} paths: {exc}", file=sys.stderr)


# Access-log GC (#448): keep the newest N events per note, per the Friston
# spec's Phase 4 ("keep the last 1,000 events per note"). Activation sums
# t^-0.5 over every row of a candidate, so old rows past this add little to
# the score but cost a read on every search.
ACCESS_LOG_KEEP_PER_NOTE = 1000


def _access_log_over_keep(conn: sqlite3.Connection, keep: int) -> bool:
    """True when at least one note has more than *keep* access rows.

    The cheap gate for gc_access_log: an index scan on idx_access_note
    (~2 ms at 60k rows) against ~50 ms for the ranking delete, so
    ensure_index can check it on every call.
    """
    return conn.execute(
        "SELECT 1 FROM access_log GROUP BY note_path HAVING COUNT(*) > ? LIMIT 1",
        (keep,),
    ).fetchone() is not None


def gc_access_log(conn: sqlite3.Connection, keep: int | None = None) -> int:
    """Delete access rows ranked past *keep* per note, newest first by
    ``timestamp DESC, id DESC``. Commits. Returns the number deleted.

    *keep* defaults to ACCESS_LOG_KEEP_PER_NOTE, read at call time. A note
    with *keep* rows or fewer is untouched, so on a log where no note
    exceeds *keep* this deletes nothing and activation is unchanged.
    """
    if keep is None:
        keep = ACCESS_LOG_KEEP_PER_NOTE
    if keep < 1:
        raise ValueError(f"gc_access_log: keep must be >= 1, got {keep}")
    cur = conn.execute(
        "DELETE FROM access_log WHERE id IN ("
        "  SELECT id FROM ("
        "    SELECT id, ROW_NUMBER() OVER ("
        "      PARTITION BY note_path ORDER BY timestamp DESC, id DESC"
        "    ) AS rn FROM access_log"
        "  ) WHERE rn > ?"
        ")",
        (keep,),
    )
    conn.commit()
    return cur.rowcount


def _gc_access_log_if_needed(conn: sqlite3.Connection) -> None:
    """ensure_index's GC step: run gc_access_log only when a note is over
    the cap. Any sqlite3.Error is reported and swallowed: a busy or locked
    access log must never fail the sync or cost the whole index."""
    try:
        keep = ACCESS_LOG_KEEP_PER_NOTE
        if _access_log_over_keep(conn, keep):
            gc_access_log(conn, keep)
    except sqlite3.Error as exc:
        print(f"[vault-index] access_log GC skipped: {_describe_error(exc)}", file=sys.stderr)


def _access_log_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]


def _backup_db(src: sqlite3.Connection, dest_path: str) -> None:
    """Copy the open DB to *dest_path* with SQLite's online backup API,
    which reads a consistent snapshot even while WAL writers are active.
    The backup is a single self-contained file in rollback-journal mode.
    """
    dest = _connect(dest_path)
    try:
        src.backup(dest)
        mode = dest.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        if mode.lower() != "delete":
            raise sqlite3.OperationalError(f"backup {dest_path} stayed in {mode} mode")
    finally:
        dest.close()
    for suffix in ("-wal", "-shm"):
        try:
            os.unlink(dest_path + suffix)
        except FileNotFoundError:
            pass


def purge_access_log(
    db_path: str,
    context_type: str,
    since_ts: float,
    *,
    apply: bool = False,
    backup_dir: str | None = None,
    list_rows: bool = False,
) -> dict:
    """Delete access_log rows of *context_type* with ``timestamp >= since_ts``
    (#448's one-off cleanup of internal-search noise).

    Dry run by default: returns ``{"applied": False, "matched": N,
    "by_day": {"YYYY-MM-DD": n}}`` (local dates) and changes nothing;
    *list_rows* adds ``"rows": [(note_path, timestamp), ...]``. With
    ``apply=True`` the DB is first copied into *backup_dir* (default
    ``~/.claude/obsidian-brain/``, 0o700; the copy is 0o600) and the copy is
    checked to hold every access row; then the rows are deleted in one
    transaction and the result adds ``deleted``, ``before_total``,
    ``after_total`` and ``backup_path``. Any backup failure raises before
    the delete, so nothing is lost without a copy.

    Raises FileNotFoundError when *db_path* does not exist (never creates
    one).
    """
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)
    conn = _connect(db_path)
    try:
        where = "context_type = ? AND timestamp >= ?"
        params = (context_type, since_ts)
        by_day: dict[str, int] = {}
        rows = conn.execute(
            f"SELECT note_path, timestamp FROM access_log WHERE {where} "
            "ORDER BY timestamp, id",
            params,
        ).fetchall()
        for _path, ts in rows:
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            by_day[day] = by_day.get(day, 0) + 1
        result: dict = {
            "applied": False,
            "matched": len(rows),
            "by_day": dict(sorted(by_day.items())),
        }
        if list_rows:
            result["rows"] = [(p, ts) for p, ts in rows]
        if not apply:
            return result

        if backup_dir is None:
            backup_dir = os.path.join(os.path.expanduser("~"), ".claude", "obsidian-brain")
        os.makedirs(backup_dir, mode=0o700, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        fd, backup_path = tempfile.mkstemp(
            prefix=f"vault-db-backup-{stamp}-", suffix=".db", dir=backup_dir
        )
        os.close(fd)  # mkstemp made it 0o600; the backup API writes into it
        pre_max = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM access_log"
        ).fetchone()[0]
        def _drop_backup() -> None:
            # Nothing was deleted, so a failed backup holds no unique data.
            for p in (backup_path, backup_path + "-wal", backup_path + "-shm", backup_path + "-journal"):
                try:
                    os.unlink(p)
                except OSError:
                    pass

        try:
            _backup_db(conn, backup_path)
            os.chmod(backup_path, 0o600)
            check = connect_read_only(backup_path)
            try:
                backed_up = _access_log_count(check)
                max_id = check.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM access_log"
                ).fetchone()[0]
            finally:
                check.close()
        except BaseException:
            _drop_backup()
            raise

        # The backup is kept only once the delete has committed; any failure
        # before that (lock at BEGIN, mismatch, DELETE error) drops it.
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Only rows the backup holds (id <= max_id) may be deleted. A row
            # inserted after the snapshot is neither backed up nor touched.
            live_in_backup = conn.execute(
                "SELECT COUNT(*) FROM access_log WHERE id <= ?", (max_id,)
            ).fetchone()[0]
            if max_id < pre_max or backed_up != live_in_backup:
                raise RuntimeError(
                    f"backup at {backup_path} holds {backed_up} access rows, "
                    f"expected {live_in_backup}; nothing deleted"
                )
            before_total = _access_log_count(conn)
            deleted = conn.execute(
                f"DELETE FROM access_log WHERE {where} AND id <= ?",
                (*params, max_id),
            ).rowcount
            after_total = _access_log_count(conn)
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            _drop_backup()
            raise
        result.update(
            applied=True,
            deleted=deleted,
            before_total=before_total,
            after_total=after_total,
            backup_path=backup_path,
        )
        return result
    finally:
        conn.close()


def batch_activations(
    db_path: str, note_paths: list[str], decay: float = 0.5
) -> dict[str, float]:
    """Compute ACT-R base-level activation for each note path.

    Returns {path: activation} with 0.0 for notes with no access history.
    Formula: ln(Σ t_i^(-decay)) where t_i = seconds since access.
    """
    if not note_paths:
        return {}

    result: dict[str, float] = {p: 0.0 for p in note_paths}

    try:
        conn = _connect(db_path)  # guard RuntimeError propagates; sqlite3.Error degrades as before
    except sqlite3.Error as exc:
        print(f"[vault-index] batch_activations failed ({len(note_paths)} paths): {exc}",
              file=sys.stderr)
        return result
    try:
        now = time.time()
        placeholders = ",".join("?" for _ in note_paths)
        rows = conn.execute(
            f"SELECT note_path, timestamp FROM access_log "
            f"WHERE note_path IN ({placeholders})",
            note_paths,
        ).fetchall()

        # Group timestamps by note_path
        accesses: dict[str, list[float]] = defaultdict(list)
        for row in rows:
            accesses[row[0]].append(row[1])

        for path, timestamps in accesses.items():
            summation = 0.0
            for ts in timestamps:
                dt = max(now - ts, 0.001)  # clamp to 1ms minimum
                summation += dt ** (-decay)
            if summation > 0.0:
                result[path] = math.log(summation)
    except sqlite3.Error as exc:
        print(f"[vault-index] batch_activations failed ({len(note_paths)} paths): {exc}",
              file=sys.stderr)
        return result
    finally:
        conn.close()

    return result


def rebuild_index(
    vault_path: str,
    folders: list[str],
    db_path: str | None = None,
    full: bool = False,
) -> dict:
    """Rebuild the vault index.

    Default (``full=False``): non-destructive incremental sync. Preserves
    Friston-architecture state (``access_log`` activation history, ``themes``,
    ``theme_members`` surprise scores + centroids) and reconciles the index
    with current vault contents via ``_sync`` (which is mtime-incremental —
    unchanged notes are not re-tokenised). Rows whose paths are outside the
    current scanned folders are removed (pytest fixture pollution cleanup).
    After the sync, orphaned ``access_log`` / ``theme_members`` rows whose
    note paths are no longer on disk are pruned and ``themes.note_count`` is
    recomputed from the surviving memberships. Themes that lose all members
    are dropped. Timeline rollups survive for projects with indexed sessions.
    This mode is right for clearing pollution or bulk vault
    edits, but it is **not** a guaranteed full rebuild of derivable index
    data for unchanged notes — if an FTS row or ``term_df`` counter has
    drifted for a note that hasn't changed on disk, only ``full=True`` will
    fix it.

    Opt-in ``full=True``: legacy destructive behavior. Deletes the entire DB
    file (plus WAL/SHM) and rebuilds from an empty schema. Friston data
    and Timeline rollups are lost. Required only when the schema is corrupt or incompatible,
    or when the derivable tables need a clean-slate rebuild.

    Returns ``{"inserted": N, "skipped": M, "unchanged": U, "malformed": F,
    "malformed_files": [...], "unreadable_dirs": Ndirs, "unreadable_dir_names": [...],
    "excluded": E, "deleted": D, "recomputed": R, "by_type": {...}}``
    (every ``_sync`` stat; ``skipped == unchanged + malformed``) plus, in
    non-destructive mode, ``"foreign_deleted"`` (rows dropped because their
    path is outside every scanned folder), ``"preserved": {...}`` and
    ``"pruned_orphans": {...}`` reporting Friston and Timeline cache counts. Both modes
    report ``"access_log_gc"``: rows dropped by gc_access_log, which
    ``pruned_orphans`` does not count (always 0 for ``full=True``).
    """
    if db_path is None:
        db_path = _default_db_path()

    db_dir = os.path.dirname(db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    # A fresh DB has nothing to preserve — fall through to full rebuild even
    # when full=False, so callers always get a working index.
    if not os.path.isfile(db_path):
        full = True

    if full:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(db_path + suffix)
            except FileNotFoundError:
                pass
            # Any other OSError (PermissionError, IsADirectoryError, EBUSY,
            # read-only filesystem, etc.) must surface — a silently-failed
            # remove would leave stale state for _init_schema to run against.

        conn = _connect(db_path)
        try:
            _init_schema(conn)
            _ensure_access_log_indexes(conn)
            _ensure_theme_indexes(conn)
            stats = _sync(conn, vault_path, folders)
            stats["backfilled"] = 0  # full wipe rebuilds all vectors from scratch
            stats["access_log_gc"] = 0  # the wipe emptied access_log
        finally:
            conn.close()
    else:
        conn = _connect(db_path)
        try:
            _init_schema(conn)
            _ensure_access_log_indexes(conn)
            if _needs_importance_migration(conn):
                _add_importance_column(conn)
            if _needs_tfidf_vector_migration(conn):
                _add_tfidf_vector_column(conn)
            _ensure_theme_indexes(conn)

            # Pre-body-column DBs require a full rebuild; _sync would crash
            # on the missing column. Fall through to full=True path.
            if _needs_body_migration(conn):
                print(
                    f"[vault-index] Preserve-mode rebuild saw legacy schema "
                    f"(missing body column); falling through to full rebuild",
                    file=sys.stderr,
                )
                conn.close()
                return rebuild_index(vault_path, folders, db_path=db_path, full=True)

            before_access = conn.execute(
                "SELECT COUNT(*) FROM access_log"
            ).fetchone()[0]
            before_themes = conn.execute(
                "SELECT COUNT(*) FROM themes"
            ).fetchone()[0]
            before_members = conn.execute(
                "SELECT COUNT(*) FROM theme_members"
            ).fetchone()[0]

            # Step 1: Targeted cleanup — drop rows whose paths are OUTSIDE
            # all scanned roots (pytest fixture pollution, stale-mounted
            # vaults, etc.). _sync itself skips these because they're not
            # under any folder it's responsible for. Done in a short
            # explicit transaction so its rollback is self-contained.
            vault_p = Path(vault_path)
            scanned_roots = [vault_p / f for f in folders]
            foreign = [
                row[0]
                for row in conn.execute("SELECT path FROM notes").fetchall()
                if not any(
                    _is_under(Path(row[0]), root) for root in scanned_roots
                )
            ]
            try:
                conn.execute("BEGIN IMMEDIATE")
                for abs_path in foreign:
                    _delete_note(conn, abs_path)
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise

            # Step 2: Incremental re-sync from disk. _sync wraps its own
            # pass in BEGIN IMMEDIATE with commit/rollback, so a mid-loop
            # failure leaves access_log (which we haven't touched) and
            # the preserved rows from Step 1 intact.
            stats = _sync(conn, vault_path, folders)
            # Rows dropped in Step 1 for being outside every scanned folder.
            # Counted so a dropped folder is visible in the report (#393).
            stats["foreign_deleted"] = len(foreign)

            # Step 3: Orphan prune for access_log / theme_members. Path-
            # format invariant: note_path columns and notes.path must all
            # store absolute paths. A caller that wrote relative paths
            # would, without this guard, have every such row classified
            # as orphan and silently purged. Sample the about-to-be-
            # deleted rows across BOTH tables — a drift in theme_members
            # alone (while access_log stays clean) would still cause
            # irreversible Friston data loss through the theme_members
            # DELETE below. Use os.path.isabs() rather than startswith("/")
            # so the check stays platform-correct.
            access_sample = conn.execute(
                "SELECT note_path FROM access_log "
                "WHERE note_path NOT IN (SELECT path FROM notes) "
                "LIMIT 5"
            ).fetchall()
            member_sample = conn.execute(
                "SELECT note_path FROM theme_members "
                "WHERE note_path NOT IN (SELECT path FROM notes) "
                "LIMIT 5"
            ).fetchall()
            sample = access_sample + member_sample
            suspicious = [
                row[0] for row in sample if not os.path.isabs(row[0])
            ]
            try:
                conn.execute("BEGIN IMMEDIATE")
                if suspicious:
                    print(
                        f"[vault-index] rebuild_index: path-format drift — "
                        f"{len(suspicious)} of {len(sample)} sampled "
                        f"access_log rows use non-absolute paths "
                        f"({suspicious!r}); skipping orphan prune to "
                        f"avoid mass data loss",
                        file=sys.stderr,
                    )
                else:
                    conn.execute(
                        "DELETE FROM access_log "
                        "WHERE note_path NOT IN (SELECT path FROM notes)"
                    )
                    conn.execute(
                        "DELETE FROM theme_members "
                        "WHERE note_path NOT IN (SELECT path FROM notes)"
                    )
                # Rollup keys are project slugs, independent of note path format.
                from obsidian_utils import slugify

                project_keys = {
                    slugify(project) for (project,) in conn.execute(
                        "SELECT DISTINCT project FROM notes "
                        "WHERE type = 'claude-session' AND project IS NOT NULL"
                    )
                }
                rollup_projects = {
                    key for (key,) in conn.execute("SELECT DISTINCT project_key FROM timeline_rollups")
                }
                pruned_rollups = conn.executemany(
                    "DELETE FROM timeline_rollups WHERE project_key = ?",
                    ((key,) for key in sorted(rollup_projects - project_keys)),
                ).rowcount
                kept_rollups = conn.execute("SELECT COUNT(*) FROM timeline_rollups").fetchone()[0]
                # Theme invariant repair: after any theme_members rows have
                # been removed (either by _delete_note during _sync or the
                # orphan-prune above), recompute themes.note_count from the
                # surviving membership set and drop themes that now have
                # zero members. Keeps assign_to_theme / _delete_note's
                # running-average centroid math self-consistent.
                conn.execute(
                    "UPDATE themes SET note_count = ("
                    "  SELECT COUNT(*) FROM theme_members "
                    "  WHERE theme_members.theme_id = themes.id"
                    ")"
                )
                conn.execute("DELETE FROM themes WHERE note_count = 0")
                # Backfill any notes that still have tfidf_vector IS NULL
                # (rows that existed before the column was added and were
                # never touched by _upsert_note since the migration).
                # READ-ONLY on term_df — does not change df counts.
                backfilled_count = _backfill_missing_tfidf_vectors(conn)
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise

            if backfilled_count > 0:
                print(
                    f"[vault-index] Backfilled {backfilled_count} missing tfidf_vector(s)",
                    file=sys.stderr,
                )
            stats["backfilled"] = backfilled_count

            # Step 4: access-log GC (#448). After the orphan prune, so the
            # two are reported apart: pruned_orphans below excludes it.
            gc_deleted = gc_access_log(conn)
            stats["access_log_gc"] = gc_deleted

            # Report preserved/pruned counts from the actual after-state
            # rather than deleted rowcount. _sync and _delete_note also
            # remove theme_members rows (and may drop last-member themes)
            # when a parent note is deleted, so a simple rowcount would
            # undercount by missing those.
            after_access = conn.execute(
                "SELECT COUNT(*) FROM access_log"
            ).fetchone()[0]
            after_themes = conn.execute(
                "SELECT COUNT(*) FROM themes"
            ).fetchone()[0]
            after_members = conn.execute(
                "SELECT COUNT(*) FROM theme_members"
            ).fetchone()[0]
            stats["preserved"] = {
                "access_log": after_access,
                "themes": after_themes,
                "theme_members": after_members,
                "timeline_rollups": kept_rollups,
            }
            stats["pruned_orphans"] = {
                "access_log": before_access - after_access - gc_deleted,
                "themes": before_themes - after_themes,
                "theme_members": before_members - after_members,
                "timeline_rollups": pruned_rollups,
            }
        finally:
            conn.close()

    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass

    return stats


def remove_note(db_path: str, note_path: str) -> None:
    """Drop one note (absolute path, as indexed) from the index, if present (#425)."""
    if not os.path.isfile(db_path):
        return
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM notes WHERE path = ?", (note_path,)).fetchone():
            _delete_note(conn, note_path)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def index_note(db_path: str, note_path: str) -> bool:
    """Index a single note file. Returns True on success, False otherwise."""
    if not os.path.isfile(db_path):
        return False

    if not os.path.isfile(note_path):
        return False

    parsed = _parse_note(note_path)
    if parsed is None:
        return False

    st = os.stat(note_path)

    try:
        conn = _connect(db_path)
    except sqlite3.Error as exc:
        # Previously this branch silently returned False — the caller
        # (upgrade_note_with_summary) would then skip theme assignment with
        # no trace in stderr, leaving operators guessing. Always leave a
        # breadcrumb so theme-pipeline declines are diagnosable.
        print(f"[vault-index] index_note could not open {db_path}: {exc}",
              file=sys.stderr)
        return False

    try:
        try:
            if parsed.get("type") in _UNINDEXED_TYPES:
                # Same rule as _sync (#471): never a row; drop a stale one.
                conn.execute("BEGIN IMMEDIATE")
                _delete_note(conn, note_path)
                conn.commit()
                return True
            # BEGIN IMMEDIATE so _upsert_note's read-modify-write
            # (_prior_tokens_for → _update_term_df → SELECT COUNT → INSERT)
            # is serialized against other writers (concurrent hooks,
            # _sync runs). Matches assign_to_theme's locking discipline.
            conn.execute("BEGIN IMMEDIATE")
            _upsert_note(conn, note_path, parsed, st.st_mtime, st.st_size)
            conn.commit()
            return True
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            print(f"[vault-index] index_note failed for {note_path}: {exc}",
                  file=sys.stderr)
            return False
    finally:
        conn.close()


def update_note_status(db_path: str, note_path: str, pre_stat: tuple[float, int] | None = None,
                       post_stat: tuple[int, int] | None = None) -> bool:
    """Refresh one indexed note's ``status`` from its file, keeping its vector (#455).

    Capture selection rewrites only frontmatter fields the index does not
    score (``status``, ``capture_*``). A full ``index_note`` would re-derive
    the TF-IDF vector against the current IDF, and that drift alone can flip
    a near-tie in the next selection. A note not indexed yet is indexed in full.

    ``pre_stat`` and ``post_stat`` are what ``set_frontmatter_fields(...,
    stat_out=)`` reports: the file's ``(st_mtime, st_size)`` read under the
    note's lock just before our own write, and the ``(st_mtime_ns, st_size)``
    that write produced. The row's mtime and size
    are stamped with the file's new ones only when (a) the row still held
    ``pre_stat``, i.e. the index had seen exactly the content we edited, and
    (b) the file still has ``post_stat``, i.e. nobody edited it after us.
    Otherwise (an external edit the index never saw, one after our write, or
    no stat given) only ``status`` changes and the row stays stale, so the
    next ``_sync`` re-indexes the content.
    """
    if not os.path.isfile(db_path) or not os.path.isfile(note_path):
        return False
    parsed = _parse_note(note_path)
    if parsed is None:
        return False
    st = os.stat(note_path)
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT mtime, size FROM notes WHERE path = ?", (note_path,)).fetchone()
        if row is None:
            updated = False
        else:
            fresh = (pre_stat is not None and post_stat is not None
                     and row["mtime"] is not None and row["size"] is not None
                     and mtime_unchanged(pre_stat[0], row["mtime"]) and pre_stat[1] == row["size"]
                     and (st.st_mtime_ns, st.st_size) == tuple(post_stat))
            if fresh:
                conn.execute("UPDATE notes SET status = ?, mtime = ?, size = ? WHERE path = ?",
                             (parsed.get("status"), st.st_mtime, st.st_size, note_path))
            else:
                conn.execute("UPDATE notes SET status = ? WHERE path = ?", (parsed.get("status"), note_path))
            conn.commit()
            updated = True
    finally:
        conn.close()
    return True if updated else index_note(db_path, note_path)


# ---------------------------------------------------------------------------
# Task-context detection
# ---------------------------------------------------------------------------


_cached_git_branch: str | None = None
_cached_git_branch_set: bool = False


def _get_git_branch() -> str | None:
    """Return the current git branch name, or None on failure. Cached per-process."""
    global _cached_git_branch, _cached_git_branch_set
    if _cached_git_branch_set:
        return _cached_git_branch
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            branch = result.stdout.strip()
            _cached_git_branch = branch
            _cached_git_branch_set = True
            return branch
    except FileNotFoundError:
        _cached_git_branch_set = True
        return None
    except Exception as exc:
        print(f"[vault-index] git branch detection failed: {exc}", file=sys.stderr)
        _cached_git_branch_set = True
        return None


def detect_task_context(caller_skill: str | None = None) -> str:
    """Detect the current task context from git branch and caller skill.

    Returns one of: 'debugging', 'standup', 'emerge', 'search', 'general'.
    Branch-based detection (fix/bug/hotfix) takes precedence over caller.
    """
    branch = _get_git_branch()
    if branch and re.match(r"^(?:refs/heads/)?(?:fix|bug|hotfix)(?:/|$)", branch.lower()):
        return "debugging"

    if caller_skill in ("standup", "emerge"):
        return caller_skill
    if caller_skill in ("vault-ask", "vault-search"):
        return "search"

    return "general"


# Weight of each note type per task context. A type missing here scores 0.5
# (see rerank_results), so tests/test_type_scores.py requires every type a
# writer emits to be listed in every context (#376).
#
# Only the "general" column is used in production today: search_vault picks a
# context only when a caller passes caller=, and no caller does. The other
# columns apply only once a caller passes caller=.
#
# A weight down-weights a note; it never excludes one. Type is 0.10 of the
# final rerank score, so a 0.0 type lowers a note's score by at most 0.05
# against the 0.5 default (0.10 against a 1.0 type). Reports (claude-stats,
# claude-check-items-report) score 0.0: they describe the vault, they are not
# knowledge. claude-emerge scores 0.0 in "emerge".
# claude-wiki (#383) weighs the same as claude-insight; the wiki-first step in
# /vault-ask, not the weight, is what puts wiki pages first.
_TYPE_SCORES_BY_CONTEXT = {
    "debugging": {
        "claude-error-fix": 1.0, "claude-session": 0.8, "claude-snapshot": 0.7,
        "claude-insight": 0.6, "claude-memory": 0.6, "claude-decision": 0.5,
        "claude-retro": 0.3, "claude-standup": 0.3, "claude-emerge": 0.1,
        "claude-wiki": 0.6,
        "claude-stats": 0.0, "claude-check-items-report": 0.0,
    },
    "standup": {
        "claude-session": 1.0, "claude-decision": 0.8, "claude-insight": 0.7,
        "claude-retro": 0.6, "claude-snapshot": 0.6, "claude-error-fix": 0.5,
        "claude-emerge": 0.4, "claude-standup": 0.3, "claude-memory": 0.3,
        "claude-wiki": 0.7,
        "claude-stats": 0.0, "claude-check-items-report": 0.0,
    },
    "search": {
        "claude-insight": 1.0, "claude-decision": 0.9, "claude-memory": 0.9,
        "claude-error-fix": 0.8, "claude-session": 0.5, "claude-retro": 0.4,
        "claude-snapshot": 0.4, "claude-standup": 0.3, "claude-emerge": 0.3,
        "claude-wiki": 1.0,
        "claude-stats": 0.0, "claude-check-items-report": 0.0,
    },
    "emerge": {
        "claude-insight": 1.0, "claude-decision": 0.9, "claude-error-fix": 0.8,
        "claude-memory": 0.8, "claude-session": 0.5, "claude-retro": 0.4,
        "claude-snapshot": 0.4, "claude-standup": 0.3, "claude-emerge": 0.0,
        "claude-wiki": 1.0,
        "claude-stats": 0.0, "claude-check-items-report": 0.0,
    },
    "general": {
        "claude-insight": 1.0, "claude-decision": 1.0, "claude-error-fix": 0.9,
        "claude-memory": 0.9, "claude-session": 0.5, "claude-retro": 0.4,
        "claude-snapshot": 0.4, "claude-standup": 0.3, "claude-emerge": 0.3,
        "claude-wiki": 1.0,
        "claude-stats": 0.0, "claude-check-items-report": 0.0,
    },
}


def get_type_scores(context: str) -> dict[str, float]:
    """Return type score mapping for the given task context.

    Falls back to 'general' for unknown contexts.
    """
    return _TYPE_SCORES_BY_CONTEXT.get(context, _TYPE_SCORES_BY_CONTEXT["general"])


# ---------------------------------------------------------------------------
# FTS search
# ---------------------------------------------------------------------------


def _sanitize_fts_query_or(query: str) -> str:
    """Build an OR-mode FTS5 query for fallback."""
    query = query.replace("-", " ")
    words = re.findall(r"[a-zA-Z0-9_/]+", query)
    if not words:
        return ""
    return " OR ".join(f'"{w}"' for w in words)


def _extract_query_terms(query: str) -> list[str]:
    """Extract individual search terms from a query string."""
    query = query.replace("-", " ")
    stripped = re.sub(r'"[^"]*"', " ", query)
    terms = re.findall(r"[a-zA-Z0-9_/]+", stripped)
    phrases = re.findall(r'"([^"]*)"', query)
    for phrase in phrases:
        terms.extend(re.findall(r"[a-zA-Z0-9_/]+", phrase))
    return [t.lower() for t in terms if len(t) > 1]


def _sanitize_fts_query(query: str) -> str:
    """Sanitize user input for FTS5 MATCH using AND-mode (implicit AND).

    Replaces hyphens with spaces (FTS5 unicode61 tokenizer treats hyphens
    as token separators, so "maintain-catalog" inside quotes becomes
    "maintain" NOT "catalog"). Quoted phrases are preserved as-is.
    Remaining words are each quoted individually and space-joined so
    FTS5 applies implicit AND — all terms must appear.
    """
    query = query.replace("-", " ")
    parts: list[str] = []
    remaining = query
    while '"' in remaining:
        start = remaining.index('"')
        end = remaining.index('"', start + 1) if '"' in remaining[start + 1:] else -1
        if end == -1:
            break
        phrase = remaining[start:end + 1]
        parts.append(phrase)
        remaining = remaining[:start] + remaining[end + 1:]
    words = re.findall(r"[a-zA-Z0-9_/]+", remaining)
    parts.extend(f'"{w}"' for w in words)
    # Filter empty phrases (e.g. '""') that could confuse FTS5
    parts = [p for p in parts if p != '""']
    if not parts:
        return ""
    # Phrase order may differ from input (phrases first, then words);
    # FTS5 implicit AND is commutative so order doesn't affect results.
    return " ".join(parts)


def _compute_proximity(body_lower: str, query_terms: list[str]) -> float:
    """Compute proximity score between query terms in text.

    Single-term: 1.0. Multi-term: 1.0 / (1.0 + min_distance / 200).
    """
    # Deduplicate terms so "sentry sentry" is treated as single-term
    unique_terms = list(dict.fromkeys(t.lower() for t in query_terms))
    if len(unique_terms) <= 1:
        return 1.0

    positions: dict[str, list[int]] = {}
    for term in unique_terms:
        term_lower = term.lower()
        pos_list: list[int] = []
        start = 0
        while True:
            idx = body_lower.find(term_lower, start)
            if idx == -1:
                break
            pos_list.append(idx)
            start = idx + 1
        if pos_list:
            positions[term_lower] = pos_list

    if len(positions) < 2:
        return 0.0

    min_dist = float("inf")
    terms_with_pos = list(positions.keys())
    for i in range(len(terms_with_pos)):
        for j in range(i + 1, len(terms_with_pos)):
            for p1 in positions[terms_with_pos[i]]:
                for p2 in positions[terms_with_pos[j]]:
                    dist = abs(p1 - p2)
                    if dist < min_dist:
                        min_dist = dist

    if min_dist == float("inf"):
        return 0.0

    return 1.0 / (1.0 + min_dist / 200)


def rerank_results(
    fts_results: list[dict],
    query_terms: list[str],
    limit: int = 15,
    db_path: str | None = None,
    task_context: str | None = None,
) -> list[dict]:
    """Rerank FTS5 results using 7 signals for context-relevant ordering.

    Signals and weights:
        proximity  0.25 — how close query terms appear in the note body
        bm25       0.20 — FTS5 BM25 relevance score (normalized)
        activation 0.20 — ACT-R base-level activation from access history
        type       0.10 — note type score adapted to task context
        recency    0.10 — exponential decay based on note age
        importance 0.10 — index value (Haiku score for session notes, derived
            3/6 for curated notes; an importance: frontmatter line overrides)
        density    0.05 — fraction of query terms matched in full text

    When ``db_path`` is None, the activation signal is 0 for all candidates.
    When ``task_context`` is None, the 'general' type scores are used.
    """
    if not fts_results:
        return []

    ranks = [r.get("rank", 0.0) for r in fts_results]
    # FTS5 bm25() returns negative values; most-negative = best match.
    # Map so that the best (most-negative) score normalises to 1.0.
    best_rank = min(ranks)   # most negative = best FTS5 match
    worst_rank = max(ranks)  # least negative = worst FTS5 match
    rank_range = worst_rank - best_rank if best_rank != worst_rank else 1.0

    today = date.today()
    type_scores = get_type_scores(task_context or "general")

    # --- Activation signal (batch lookup) ---
    note_paths = [r.get("path", "") for r in fts_results]
    if db_path:
        raw_activations = batch_activations(db_path, note_paths)
    else:
        raw_activations = {p: 0.0 for p in note_paths}

    # Normalize activations to [0, 1] — non-zero values (including negatives) get mapped
    nonzero_acts = [v for v in raw_activations.values() if v != 0.0]
    if nonzero_acts:
        act_min = min(nonzero_acts)
        act_max = max(nonzero_acts)
        act_range = act_max - act_min
    else:
        act_min = 0.0
        act_range = 1.0

    scored: list[tuple[float, dict]] = []
    for r in fts_results:
        body = r.get("body", "") or ""
        full_text = f"{r.get('title', '')} {r.get('tags', '')} {body}".lower()

        proximity = _compute_proximity(body.lower(), query_terms)

        bm25_norm = (worst_rank - r.get("rank", worst_rank)) / rank_range

        type_score = type_scores.get(r.get("type", ""), 0.5)

        try:
            note_date = date.fromisoformat(r.get("date", "") or "")
            days_old = max((today - note_date).days, 0)
        except (ValueError, TypeError):
            days_old = 365
        recency = 0.5 ** (days_old / 30)

        if query_terms:
            matched = sum(
                1 for t in query_terms
                if re.search(r'\b' + re.escape(t) + r'\b', full_text)
            )
            density = matched / len(query_terms)
        else:
            density = 1.0

        # Activation (normalized)
        raw_act = raw_activations.get(r.get("path", ""), 0.0)
        if raw_act == 0.0:
            activation_norm = 0.0
        elif act_range == 0.0:
            activation_norm = 1.0  # all accessed notes share same score
        else:
            # Reserve 0.0 for "no history"; accessed notes map to (0, 1]
            activation_norm = 0.01 + ((raw_act - act_min) / act_range) * 0.99

        # Importance (0-1 scale from frontmatter 1-10)
        raw_importance = r.get("importance", 5)
        if raw_importance is None:
            raw_importance = 5
        try:
            raw_importance = max(1, min(10, int(raw_importance)))
        except (TypeError, ValueError):
            raw_importance = 5
        importance_norm = raw_importance / 10.0

        final = (
            0.25 * proximity
            + 0.20 * bm25_norm
            + 0.20 * activation_norm
            + 0.10 * type_score
            + 0.10 * recency
            + 0.10 * importance_norm
            + 0.05 * density
        )

        r_copy = dict(r)
        r_copy["rerank_score"] = round(final, 4)
        scored.append((final, r_copy))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [r for _, r in scored[:limit]]


def search_vault(
    db_path: str,
    query: str,
    project: str | None = None,
    note_type: str | None = None,
    limit: int = 15,
    caller: str | None = None,
    include_vectors: bool = False,
    log_access: bool = True,
    include_provisional: bool = True,
    min_results: int = 0,
) -> list[dict]:
    """Full-text search over the vault index.

    Returns up to ``limit`` results (default 15) as a list of dicts
    containing note metadata plus the initial FTS ``rank`` and reranked
    ``rerank_score``. The note ``body`` is used internally for reranking
    but is removed before results are returned.

    Candidates are retrieved with BM25 column weighting (title=10x,
    tags=5x), then reranked with a 7-signal scorer for context relevance.
    Falls back to OR-mode if the AND query returns no candidates. With
    ``min_results > 0``, also fills from OR-mode when AND returns fewer than
    ``min_results`` candidates, reranking each leg separately and keeping AND
    results first, up to ``limit``. Nonpositive values (default 0) disable
    this extra fill.

    The optional ``caller`` parameter (e.g. 'vault-search', 'standup')
    drives task-context detection for context-adaptive type scoring.

    When ``include_vectors=True`` each result dict contains a decoded
    ``tfidf_vector`` key (``dict[str, float]`` or ``None`` for notes with no
    stored vector).  Default is ``False`` — callers that do not need the
    vector pay no overhead and the key is absent (backward-compatible).

    Every result dict carries an ``or_fallback`` boolean: ``True`` when the
    row was retrieved via OR-mode (fallback or opt-in fill), ``False`` on
    the normal AND path.

    Each returned hit is logged as a ``search`` access, which feeds ACT-R
    activation in the rerank. Pass ``log_access=False`` from any search that
    is not a person or agent retrieving notes (dedup checks, wiki lookup,
    tuning scripts): logging those turned activation into noise (#448).

    ``include_provisional=False`` leaves out auto-captured notes that capture
    selection did not promote (``status: provisional``, #455). The default
    keeps them, so dedup (``find_match``, ``/compress``) still sees them.
    """
    if not os.path.isfile(db_path):
        return []

    sanitized = _sanitize_fts_query(query)
    if not sanitized:
        return []

    query_terms = _extract_query_terms(query)

    try:
        conn = _connect(db_path)
    except sqlite3.Error as exc:
        print(f"[vault-index] search_vault could not connect: {exc}",
              file=sys.stderr)
        return []

    candidate_limit = min(limit * 3, 50)

    try:
        filter_sql = ""
        filter_params: list = []
        if project:
            filter_sql += "AND n.project = ? "
            filter_params.append(project)
        if note_type:
            filter_sql += "AND n.type = ? "
            filter_params.append(note_type)
        if not include_provisional:
            filter_sql += f"AND {NOT_PROVISIONAL_SQL.format(p='n.')} "

        # Optionally include the stored TF-IDF vector column.
        vector_col = ", n.tfidf_vector" if include_vectors else ""
        sql = (
            "SELECT n.path, n.type, n.date, n.project, n.title, n.tags, n.status, "
            "n.source_session, n.source_note, n.size, n.body, n.importance"
            + vector_col + ", "
            "bm25(notes_fts, 10.0, 1.0, 5.0) AS rank "
            "FROM notes_fts f "
            "JOIN notes n ON n.rowid = f.rowid "
            "WHERE notes_fts MATCH ? "
            + filter_sql
            + "ORDER BY rank LIMIT ?"
        )
        params: list = [sanitized] + filter_params + [candidate_limit]

        rows = conn.execute(sql, params).fetchall()
        candidates = [dict(row) for row in rows]
        # AND path — mark all candidates as non-fallback.
        # or_fallback is consumed by compress_guard.is_high_confidence_match:
        # OR-fallback hits that lack a stored tfidf_vector are rejected (fail-closed)
        # because only generic tokens matched and semantic closeness cannot be confirmed.
        # AND-path hits (or_fallback=False) without a vector remain fail-open.
        for c in candidates:
            c["or_fallback"] = False

        or_candidates: list[dict] = []
        # OR fallback when AND returns nothing
        if not candidates:
            or_query = _sanitize_fts_query_or(query)
            if or_query:
                print(f"[vault-index] AND query returned 0 results; falling back to OR",
                      file=sys.stderr)
                or_params: list = [or_query] + filter_params + [candidate_limit]
                rows = conn.execute(sql, or_params).fetchall()
                candidates = [dict(row) for row in rows]
                # OR path — mark all candidates as fallback rows.
                # Consumed by compress_guard: OR-fallback hits without a stored vector
                # are rejected (fail-closed) to prevent false-positive dedup matches.
                for c in candidates:
                    c["or_fallback"] = True
        elif len(candidates) < min_results:
            or_query = _sanitize_fts_query_or(query)
            if or_query:
                or_params = [or_query] + filter_params + [candidate_limit]
                try:
                    rows = conn.execute(sql, or_params).fetchall()
                except sqlite3.Error as exc:
                    # Fill is optional: preserve the successful AND leg.
                    print(f"[vault-index] search_vault OR fill failed: {exc}",
                          file=sys.stderr)
                else:
                    and_paths = {c["path"] for c in candidates}
                    for row in rows:
                        if row["path"] not in and_paths:
                            c = dict(row)
                            c["or_fallback"] = True
                            or_candidates.append(c)

        task_context = detect_task_context(caller_skill=caller) if caller else None
        results = rerank_results(
            candidates, query_terms, limit,
            db_path=db_path, task_context=task_context,
        )
        if or_candidates:
            # BM25 ranks from distinct MATCH queries are not comparable.
            or_results = rerank_results(
                or_candidates, query_terms, limit,
                db_path=db_path, task_context=task_context,
            )
            results = (results + or_results)[:limit]
        # Log access for returned results (single connection, one commit).
        # Per-row project preserves each note's project attribution for
        # per-project analytics, even when the search itself was unscoped.
        if log_access:
            _batch_log_access(
                conn,
                [r["path"] for r in results],
                "search",
                project=[r.get("project") for r in results],
            )
        # Strip body — callers don't need it.
        # Decode tfidf_vector when requested (None-safe); leave key absent otherwise.
        for r in results:
            r.pop("body", None)
            if include_vectors:
                raw = r.get("tfidf_vector")
                if raw:
                    try:
                        r["tfidf_vector"] = json.loads(raw)
                    except (json.JSONDecodeError, ValueError):
                        print(
                            f"[vault-index] corrupt tfidf_vector for {r.get('path')!r}; treating as None",
                            file=sys.stderr,
                        )
                        r["tfidf_vector"] = None
                else:
                    r["tfidf_vector"] = None
        return results

    except sqlite3.Error as exc:
        print(f"[vault-index] search_vault query failed: {exc}",
              file=sys.stderr)
        return []
    finally:
        conn.close()


def compute_query_vector(
    db_path: str,
    query: str,
) -> dict[str, float]:
    """Compute a sparse TF-IDF vector for ``query`` against the live corpus.

    Takes a db_path (like :func:`search_vault`) and manages its own connection
    via :func:`_connect`, closing it in a ``finally`` block.

    Uses the same tokenization and IDF weighting as ``_upsert_note`` but does
    NOT pre-increment ``total_docs`` (that pre-increment exists because a new
    note is about to be inserted); ``_compute_tfidf_vector`` still adds 1
    internally, so effective N = COUNT(*)+1 for a query vs COUNT(*)+2 for a
    fresh insert — a one-document offset, negligible at any realistic corpus
    size.

    Returns ``{}`` for an empty string or a query whose tokens are all
    stopwords — callers should treat ``{}`` as a signal to skip cosine gating.

    Propagates ``sqlite3.Error`` on DB query failure; callers are responsible
    for catching.
    """
    tokens = _tokenize_for_tfidf(query)
    if not tokens:
        return {}

    conn = _connect(db_path)
    try:
        total_docs = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        unique_terms = list(set(tokens))
        term_df: dict[str, int] = {}
        for i in range(0, len(unique_terms), 900):
            chunk = unique_terms[i : i + 900]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT term, df FROM term_df WHERE term IN ({placeholders})",
                chunk,
            ).fetchall()
            term_df.update(dict(rows))
        return _compute_tfidf_vector(tokens, term_df, total_docs, top_k=50)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Keyword extraction
# ---------------------------------------------------------------------------


def extract_keywords(text: str, limit: int = 8) -> list[str]:
    """Extract keywords from text, removing stopwords and short words.

    Returns up to `limit` keywords ordered by frequency.
    """
    words = re.findall(r"[a-zA-Z][a-zA-Z0-9_-]*", text.lower())
    # Filter stopwords and words <= 2 chars
    filtered = [w for w in words if w not in _STOPWORDS and len(w) > 2]

    # Count frequency
    freq: dict[str, int] = {}
    for w in filtered:
        freq[w] = freq.get(w, 0) + 1

    # Sort by frequency descending, then alphabetically
    ranked = sorted(freq.keys(), key=lambda w: (-freq[w], w))
    return ranked[:limit]


# ---------------------------------------------------------------------------
# Layered ranking query
# ---------------------------------------------------------------------------


def query_related_notes(
    db_path: str,
    project: str,
    session_ids: list[str],
    session_tags: list[str],
    session_summary: str,
    note_types: list[str] | None = None,
    limit: int = 20,
    include_provisional: bool = False,
    max_retros: int = RELATED_MAX_RETROS,
) -> list[dict]:
    """Find notes related to current context using layered ranking.

    Layer 1: Backlinks (notes whose source_session is in session_ids)
    Layer 2: Tag overlap (claude/topic/* tags)
    Layer 3: FTS keyword search on session summary

    Returns up to `limit` results, filling slots layer by layer. Provisional
    auto-captured notes (#455) are left out of every layer unless
    ``include_provisional`` is set. At most ``max_retros`` ``claude-retro``
    notes are kept, the first ones in layer order (#458, ``select_related``).
    A later layer runs while fewer than ``limit`` rows are selectable, and
    Layer 3 pages through its ranked matches until ``limit`` rows are
    selectable or the matches run out. The list is short only when fewer
    than ``limit`` rows match at all.
    """
    if not os.path.isfile(db_path):
        return []

    try:
        conn = _connect(db_path)
    except sqlite3.Error as exc:
        print(f"[vault-index] query_related_notes could not connect: {exc}",
              file=sys.stderr)
        return []

    try:
        results: list[dict] = []
        seen_paths: set[str] = set()

        type_filter = ""
        type_params: list = []
        if note_types:
            placeholders = ",".join("?" for _ in note_types)
            type_filter = f"AND type IN ({placeholders})"
            type_params = list(note_types)
        if not include_provisional:
            type_filter += f" AND {NOT_PROVISIONAL_SQL.format(p='')}"

        # Layer 1: Backlinks — notes whose source_session matches loaded sessions
        if session_ids:
            placeholders = ",".join("?" for _ in session_ids)
            sql = (
                f"SELECT path, type, date, project, title, tags, status, "
                f"source_session, source_note, size "
                f"FROM notes WHERE source_session IN ({placeholders}) "
                f"AND project = ? "
                f"{type_filter} "
                f"ORDER BY date DESC"
            )
            try:
                rows = conn.execute(sql, session_ids + [project] + type_params).fetchall()
                for row in rows:
                    d = dict(row)
                    d["layer"] = "backlink"
                    if d["path"] not in seen_paths:
                        results.append(d)
                        seen_paths.add(d["path"])
            except sqlite3.Error as exc:
                print(f"[vault-index] Layer 1 (backlinks) query failed: {exc}",
                      file=sys.stderr)

        # Layer 2: Tag overlap (claude/topic/* tags)
        def _short() -> bool:
            # Count with the selection rule, so skipped retros never stop a layer early.
            return len(select_related(results, limit, max_retros)) < limit

        topic_tags = [t for t in session_tags if t.startswith("claude/topic/")]
        if topic_tags and _short():
            for tag in topic_tags:
                if not _short():
                    break
                escaped_tag = tag.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                sql = (
                    f"SELECT path, type, date, project, title, tags, status, "
                    f"source_session, source_note, size "
                    f"FROM notes WHERE tags LIKE ? ESCAPE '\\' AND project = ? "
                    f"{type_filter} "
                    f"ORDER BY date DESC"
                )
                try:
                    rows = conn.execute(
                        sql, [f"%{escaped_tag}%", project] + type_params
                    ).fetchall()
                    for row in rows:
                        d = dict(row)
                        d["layer"] = "tag"
                        if d["path"] not in seen_paths:
                            results.append(d)
                            seen_paths.add(d["path"])
                except sqlite3.Error as exc:
                    print(f"[vault-index] Layer 2 (tags) query failed: {exc}",
                          file=sys.stderr)

        # Layer 3: FTS keyword search
        if _short() and session_summary:
            keywords = extract_keywords(session_summary)
            if keywords:
                # Layer 3 uses OR-mode: keyword discovery benefits from
                # recall over precision (5-8 keywords rarely all co-occur).
                fts_query = _sanitize_fts_query_or(" ".join(keywords))
                if fts_query:
                    # #458: page through the ranked matches until the selection has
                    # `limit` rows or the matches run out, so retros that outrank
                    # every other match cannot leave the list short. Rows already
                    # taken come back from FTS and dedup drops them.
                    page = max(limit * 2, 20)
                    sql = (
                        f"SELECT n.path, n.type, n.date, n.project, n.title, n.tags, "
                        f"n.status, n.source_session, n.source_note, n.size "
                        f"FROM notes_fts f "
                        f"JOIN notes n ON n.rowid = f.rowid "
                        f"WHERE notes_fts MATCH ? AND n.project = ? "
                        f"{type_filter} "
                        f"ORDER BY f.rank, n.rowid LIMIT ? OFFSET ?"
                    )
                    try:
                        offset = 0
                        while _short():
                            rows = conn.execute(
                                sql, [fts_query, project] + type_params + [page, offset]
                            ).fetchall()
                            for row in rows:
                                d = dict(row)
                                d["layer"] = "fts"
                                if d["path"] not in seen_paths:
                                    results.append(d)
                                    seen_paths.add(d["path"])
                            if len(rows) < page:
                                break
                            offset += page
                    except sqlite3.Error as exc:
                        print(f"[vault-index] Layer 3 (FTS) query failed: {exc}",
                              file=sys.stderr)

        selected = select_related(results, limit, max_retros)
        # Log access for returned results (single connection, one commit)
        _batch_log_access(
            conn,
            [r["path"] for r in selected],
            "related",
            project=project,
        )
        return selected
    finally:
        conn.close()

