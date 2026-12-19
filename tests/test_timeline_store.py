from contextlib import closing

import vault_index
from timeline_store import load_rows


def test_missing_index_and_table(tmp_path):
    db = str(tmp_path / "vault.db")
    assert load_rows(db, "project") == {}
    assert not (tmp_path / "vault.db").exists()
    with closing(vault_index._connect(db)):
        pass
    assert load_rows(db, "project") == {}


def test_project_scoped_rows(tmp_path):
    db = str(tmp_path / "vault.db")
    vault_index.ensure_index(str(tmp_path), [], db_path=db)
    with closing(vault_index._connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO timeline_rollups (project_key, period, level, fingerprint, status, "
            "leaf_count, prompt_version, built_at) VALUES (?, '2026-Q4', 4, '', 'pending', 6, 't1', '')",
            [("project",), ("other",)],
        )
    assert list(load_rows(db, "project")) == ["2026-Q4"]
    assert load_rows(db, "project")["2026-Q4"]["project_key"] == "project"
    assert load_rows(db, "absent") == {}
