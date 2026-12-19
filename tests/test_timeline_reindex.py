from contextlib import closing
from pathlib import Path

import vault_index

COLUMNS = {
    "project_key", "period", "level", "fingerprint", "status", "line", "cited",
    "children", "leaf_count", "attempts", "fail_reason", "model",
    "prompt_version", "built_at", "pending_since",
}


def test_rebuild_preserves_and_prunes_timeline_rows(tmp_path):
    folder = tmp_path / "sessions"
    folder.mkdir()
    (folder / "active.md").write_text(
        "---\ntype: claude-session\nproject: Active Project\ndate: 2026-12-01\n---\n",
        encoding="utf-8",
    )
    (folder / "insight.md").write_text(
        "---\ntype: claude-insight\nproject: retired\ndate: 2026-12-01\n---\n",
        encoding="utf-8",
    )
    db = str(tmp_path / "index.db")
    vault_index.ensure_index(str(tmp_path), ["sessions"], db_path=db)
    with closing(vault_index._connect(db)) as conn, conn:
        assert {row[1] for row in conn.execute("PRAGMA table_info(timeline_rollups)")} == COLUMNS
        conn.executemany(
            "INSERT INTO timeline_rollups (project_key, period, level, fingerprint, status, "
            "leaf_count, prompt_version, built_at) VALUES (?, '2026-Q4', 4, '', 'pending', 6, 't1', '')",
            [("active-project",), ("retired",)],
        )
    stats = vault_index.rebuild_index(str(tmp_path), ["sessions"], db_path=db)
    assert stats["preserved"]["timeline_rollups"] == 1
    assert stats["pruned_orphans"]["timeline_rollups"] == 1
    with closing(vault_index.connect_read_only(db)) as conn:
        assert conn.execute("SELECT project_key FROM timeline_rollups").fetchall() == [("active-project",)]
    stats = vault_index.rebuild_index(str(tmp_path), ["sessions"], db_path=db)
    assert stats["preserved"]["timeline_rollups"] == 1
    assert stats["pruned_orphans"]["timeline_rollups"] == 0
    vault_index.rebuild_index(str(tmp_path), ["sessions"], db_path=db, full=True)
    with closing(vault_index.connect_read_only(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM timeline_rollups").fetchone() == (0,)


def test_vault_reindex_skill_warns_and_reports_rollups():
    skill = (Path(__file__).resolve().parents[1] / "skills/vault-reindex/SKILL.md").read_text()
    warning = skill.split("### Step 2", 1)[1].split("### Step 3", 1)[0]
    assert "timeline_rollups" in warning and "**delete**" in warning
    assert "`timeline_rollups`: `<timeline_rollups>`" in skill
    assert "`<pruned_timeline_rollups>`" in skill
