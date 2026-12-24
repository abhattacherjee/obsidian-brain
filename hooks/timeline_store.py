"""Read and write the timeline rollup cache. The only timeline code that reads or writes its table."""

from contextlib import closing, contextmanager
from pathlib import Path

import vault_index

COLUMNS = (
    "project_key", "period", "level", "fingerprint", "status", "line", "cited", "children",
    "leaf_count", "attempts", "fail_reason", "model", "prompt_version", "built_at", "pending_since",
)


def load_rows(db_path: str, project_key: str, *, require_table: bool = False) -> dict:
    """Read the project's cache rows, keyed by period."""
    if not Path(db_path).is_file():
        if require_table:
            raise FileNotFoundError(db_path)
        return {}

    with closing(vault_index.connect_read_only(db_path)) as conn:
        try:
            cursor = conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM timeline_rollups WHERE project_key = ?",
                (project_key,),
            )
        except vault_index.sqlite3.OperationalError as exc:
            if "no such table: timeline_rollups" not in str(exc):
                raise
            if require_table:
                raise FileNotFoundError("timeline_rollups") from exc
            return {}
        return {row[1]: dict(zip(COLUMNS, row)) for row in cursor}


@contextmanager
def _transaction(db_path: str):
    """One short write transaction: commit on success, roll back on any error."""
    with closing(vault_index._connect(db_path)) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def save_rows(db_path: str, project_key: str, rows: list) -> None:
    """Insert rows, or replace the stored row of the same period."""
    with _transaction(db_path) as conn:
        for row in rows:
            conn.execute(
                f"INSERT OR REPLACE INTO timeline_rollups ({', '.join(COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in COLUMNS)})",
                (project_key, *(row[name] for name in COLUMNS[1:])),
            )


def delete_periods(db_path: str, project_key: str, periods) -> int:
    """Delete the named periods and return how many rows went."""
    with _transaction(db_path) as conn:
        return sum(
            conn.execute(
                "DELETE FROM timeline_rollups WHERE project_key = ? AND period = ?",
                (project_key, period),
            ).rowcount
            for period in periods
        )


def mark_pending(db_path: str, project_key: str, waiting, missing, today: str) -> None:
    """Start the batching clock where it is not running yet.

    ``waiting`` names stale or failed periods: only their clock changes.
    ``missing`` holds full rows for periods with nothing usable stored. A failed
    row with an old fingerprint is reset, but its clock keeps running.
    """
    with _transaction(db_path) as conn:
        for period in waiting:
            conn.execute(
                "UPDATE timeline_rollups SET pending_since = ? "
                "WHERE project_key = ? AND period = ? AND pending_since IS NULL",
                (today, project_key, period),
            )
        for row in missing:
            conn.execute(
                "UPDATE timeline_rollups SET pending_since = COALESCE(pending_since, ?), "
                "status = 'pending', fingerprint = ?, line = '', cited = '[]', children = ?, "
                "leaf_count = ?, attempts = 0, fail_reason = NULL, prompt_version = ? "
                "WHERE project_key = ? AND period = ?",
                (today, row["fingerprint"], row["children"], row["leaf_count"],
                 row["prompt_version"], project_key, row["period"]),
            )
            conn.execute(
                "INSERT INTO timeline_rollups (project_key, period, level, fingerprint, "
                "status, children, leaf_count, prompt_version, built_at, pending_since) "
                "VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, '', ?) "
                "ON CONFLICT (project_key, period) DO NOTHING",
                (project_key, row["period"], row["level"], row["fingerprint"], row["children"],
                 row["leaf_count"], row["prompt_version"], today),
            )


def clear_pending(db_path: str, project_key: str, periods) -> None:
    """Stop the batching clock of periods that are fresh again."""
    with _transaction(db_path) as conn:
        for period in periods:
            conn.execute(
                "UPDATE timeline_rollups SET pending_since = NULL "
                "WHERE project_key = ? AND period = ?",
                (project_key, period),
            )
