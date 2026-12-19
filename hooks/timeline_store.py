"""Read the timeline rollup cache without creating or updating it."""

from contextlib import closing
from pathlib import Path

import vault_index


def load_rows(db_path: str, project_key: str, *, require_table: bool = False) -> dict:
    """Read the project's cache rows, keyed by period."""
    if not Path(db_path).is_file():
        if require_table:
            raise FileNotFoundError(db_path)
        return {}

    with closing(vault_index.connect_read_only(db_path)) as conn:
        try:
            cursor = conn.execute(
                "SELECT project_key, period, level, fingerprint, status, line, cited, "
                "children, leaf_count, attempts, fail_reason, model, prompt_version, "
                "built_at, pending_since FROM timeline_rollups WHERE project_key = ?",
                (project_key,),
            )
        except vault_index.sqlite3.OperationalError as exc:
            if "no such table: timeline_rollups" not in str(exc):
                raise
            if require_table:
                raise FileNotFoundError("timeline_rollups") from exc
            return {}
        columns = [field[0] for field in cursor.description]
        return {row[1]: dict(zip(columns, row)) for row in cursor}
