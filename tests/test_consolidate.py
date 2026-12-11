import os, re, sys, json, sqlite3
from unittest.mock import patch
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "hooks")))
import clustering
import consolidate_cli
import vault_index


def _seed_notes(db, specs):
    conn = sqlite3.connect(db)
    for path, project, vec in specs:
        conn.execute(
            "INSERT INTO notes (path, type, project, title, body, mtime, tfidf_vector) "
            "VALUES (?, 'session', ?, ?, 'b', 1.0, ?)",
            (path, project, path, json.dumps(vec)),
        )
    conn.commit()
    conn.close()


@pytest.fixture
def db(tmp_vault, monkeypatch):
    p = str(tmp_vault / "c.db")
    vault_index.ensure_index(str(tmp_vault), ["claude-sessions"], db_path=p)
    monkeypatch.setenv("OBSIDIAN_BRAIN_DB", p)
    # config points at the vault
    monkeypatch.setattr(consolidate_cli, "load_config",
                        lambda: {"vault_path": str(tmp_vault)})
    return p


def _fake_names(clusters, model="haiku", timeout=120):
    return ([{"name": f"Theme {i}", "summary": "s"} for i in range(len(clusters))], None)


def _seed_theme(db, items, theme_id=1):
    _seed_notes(db, [(path, "proj", vec) for path, vec in items])
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO themes (id,name,summary,centroid,note_count,created_date,updated_date,project) "
        "VALUES (?,'Mixed','s','{}',?,'d','d','proj')",
        (theme_id, len(items)),
    )
    conn.executemany(
        "INSERT INTO theme_members VALUES (?,?,0.9,0.0,'d')",
        [(theme_id, path) for path, _ in items],
    )
    conn.commit()
    conn.close()


def _two_groups(prefix=""):
    return [(f"{prefix}{term}{i}.md", {term: 1.0}) for term in ("a", "b") for i in range(3)]


def _outliers(count):
    return [(f"outlier{i}.md", {f"unique{i}": 1.0}) for i in range(count)]


def _theme_rows(db):
    conn = sqlite3.connect(db)
    try:
        return (
            conn.execute("SELECT * FROM themes ORDER BY id").fetchall(),
            conn.execute("SELECT * FROM theme_members ORDER BY theme_id, note_path").fetchall(),
        )
    finally:
        conn.close()


def test_consolidate_seeds_clusters_of_three_plus(db):
    _seed_notes(db, [
        ("a.md", "proj", {"x": 1.0, "y": 0.9}),
        ("b.md", "proj", {"x": 1.0, "y": 0.8}),
        ("c.md", "proj", {"x": 0.9, "y": 1.0}),
        ("z.md", "proj", {"q": 1.0}),  # singleton, no theme
    ])
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        consolidate_cli.run_consolidate(full=False)
    conn = sqlite3.connect(db)
    themes = conn.execute("SELECT name, note_count, project FROM themes").fetchall()
    members = conn.execute("SELECT note_path FROM theme_members ORDER BY note_path").fetchall()
    conn.close()
    assert len(themes) == 1
    assert themes[0][1] == 3 and themes[0][2] == "proj"
    assert [m[0] for m in members] == ["a.md", "b.md", "c.md"]


def test_consolidate_is_incremental_by_default(db):
    # Pre-existing theme + member; default run must NOT delete it.
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO themes (name, summary, centroid, note_count, created_date, updated_date, project) "
                 "VALUES ('Existing','s','{}',1,'2026-01-01','2026-01-01','proj')")
    conn.execute("INSERT INTO theme_members (theme_id, note_path, similarity, surprise, added_date) "
                 "VALUES (1,'old.md',0.9,0.7,'2026-01-01')")
    conn.commit(); conn.close()
    _seed_notes(db, [("a.md","proj",{"x":1.0}),("b.md","proj",{"x":1.0}),("c.md","proj",{"x":1.0})])
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        consolidate_cli.run_consolidate(full=False)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM themes").fetchone()[0] == 2  # existing + 1 new
    assert conn.execute("SELECT surprise FROM theme_members WHERE note_path='old.md'").fetchone()[0] == 0.7
    conn.close()


def test_consolidate_full_wipes_then_reclusters(db):
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO themes (name, summary, centroid, note_count, created_date, updated_date, project) "
                 "VALUES ('Stale','s','{}',1,'2026-01-01','2026-01-01','proj')")
    conn.execute("INSERT INTO theme_members (theme_id, note_path, similarity, surprise, added_date) "
                 "VALUES (1,'old.md',0.9,0.7,'2026-01-01')")
    conn.commit(); conn.close()
    _seed_notes(db, [("a.md","proj",{"x":1.0}),("b.md","proj",{"x":1.0}),("c.md","proj",{"x":1.0})])
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        consolidate_cli.run_consolidate(full=True)
    conn = sqlite3.connect(db)
    names = [r[0] for r in conn.execute("SELECT name FROM themes").fetchall()]
    assert "Stale" not in names  # wiped
    assert conn.execute("SELECT COUNT(*) FROM theme_members WHERE note_path='old.md'").fetchone()[0] == 0
    conn.close()


def test_consolidate_per_project_scoping(db):
    _seed_notes(db, [
        ("p1/a.md","proj1",{"x":1.0}),("p1/b.md","proj1",{"x":1.0}),("p1/c.md","proj1",{"x":1.0}),
        ("p2/a.md","proj2",{"x":1.0}),("p2/b.md","proj2",{"x":1.0}),("p2/c.md","proj2",{"x":1.0}),
    ])
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        consolidate_cli.run_consolidate(full=False)
    conn = sqlite3.connect(db)
    projs = sorted(r[0] for r in conn.execute("SELECT project FROM themes").fetchall())
    conn.close()
    assert projs == ["proj1", "proj2"]  # two separate themes, never merged across projects


def test_consolidate_haiku_failure_uses_deterministic_fallback_name(db):
    _seed_notes(db, [("a.md","proj",{"alpha":1.0,"beta":0.5,"gamma":0.3}),
                     ("b.md","proj",{"alpha":1.0,"beta":0.6,"gamma":0.2}),
                     ("c.md","proj",{"alpha":0.9,"beta":0.5,"gamma":0.4})])
    with patch("consolidate_cli.generate_theme_names", lambda *a, **k: (None, "haiku_timeout")):
        consolidate_cli.run_consolidate(full=False)
    conn = sqlite3.connect(db)
    name = conn.execute("SELECT name FROM themes").fetchone()[0]
    conn.close()
    assert name == "alpha / beta / gamma"  # top-3 centroid terms by weight, joined by " / "


def test_stats_reports_counts(db, capsys):
    _seed_notes(db, [("a.md","proj",{"x":1.0}),("b.md","proj",{"x":1.0}),("c.md","proj",{"x":1.0}),
                     ("u.md","proj",{"q":1.0})])
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        consolidate_cli.run_consolidate(full=False)
    consolidate_cli.run_stats()
    out = capsys.readouterr().out
    assert "THEMES=1" in out
    assert "UNASSIGNED=1" in out.splitlines()  # u.md never clustered


def test_merge_combines_members_and_drops_second(db):
    conn = sqlite3.connect(db)
    for tid, name in [(1,"A"),(2,"B")]:
        conn.execute("INSERT INTO themes (id,name,summary,centroid,note_count,created_date,updated_date,project) "
                     "VALUES (?,?,?,?,?,?,?,?)",(tid,name,"s",json.dumps({"x":1.0}),1,"d","d","proj"))
    conn.execute("INSERT INTO theme_members VALUES (1,'a.md',0.9,0.0,'2026-01-01')")
    conn.execute("INSERT INTO theme_members VALUES (2,'b.md',0.9,0.0,'2026-01-01')")
    # member vectors must exist for centroid recompute — use DISTINCT terms so
    # the merged centroid is detectable (x:0.5, y:0.5), not a collapse to one term.
    conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                 "VALUES ('a.md','session','proj','t','b',1.0,?)", (json.dumps({"x":1.0}),))
    conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                 "VALUES ('b.md','session','proj','t','b',1.0,?)", (json.dumps({"y":1.0}),))
    conn.commit(); conn.close()
    consolidate_cli.run_merge(1, 2)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM themes WHERE id=2").fetchone()[0] == 0
    assert conn.execute("SELECT note_count FROM themes WHERE id=1").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM theme_members WHERE theme_id=1").fetchone()[0] == 2
    # assert centroid is recomputed from both members' distinct term vectors
    import json as _json
    cen = _json.loads(conn.execute("SELECT centroid FROM themes WHERE id=1").fetchone()[0])
    conn.close()
    assert cen == pytest.approx({"x": 0.5, "y": 0.5})


def test_split_breaks_theme_into_subclusters(db):
    # one theme holding two clearly-separate groups -> split into two themes
    _seed_theme(db, _two_groups())
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        consolidate_cli.run_split(1)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM themes WHERE id=1").fetchone()[0] == 0  # old gone
    assert conn.execute("SELECT COUNT(*) FROM themes").fetchone()[0] == 2  # two sub-themes
    conn.close()


def test_split_searches_for_threshold_that_keeps_both_groups(db, capsys):
    # Within-group cosine is about 0.64–0.66. Only the two bridge notes
    # connect across groups, at about 0.58.
    items = []
    for term in ("a", "b"):
        items.append((f"{term}0.md", {term: 0.65, "bridge": 0.76}))
        for i in (1, 2):
            items.append((f"{term}{i}.md", {term: 0.775, "bridge": 0.2, f"{term}{i}": 0.6}))
    assert len(clustering.cluster_vectors(items, 0.50, 3)) == 1
    assert len(clustering.cluster_vectors(items, 0.55, 3)) == 1
    assert len(clustering.cluster_vectors(items, 0.60, 3)) == 2
    assert len(clustering.cluster_vectors(items, 0.70, 3)) < 2
    _seed_theme(db, items)

    with patch("consolidate_cli.generate_theme_names", _fake_names):
        assert consolidate_cli.run_split(1) is True

    assert capsys.readouterr().out.splitlines() == [
        "SPLIT theme=1 into=2 kept=6 orphaned=0 threshold=0.60",
    ]
    themes, members = _theme_rows(db)
    assert [row[4] for row in themes] == [3, 3]
    assert sorted(row[1] for row in members) == sorted(path for path, _ in items)


def test_split_refuses_to_orphan_most_members(db, capsys):
    _seed_theme(db, _two_groups() + _outliers(14))
    before = _theme_rows(db)

    with patch("consolidate_cli.generate_theme_names", _fake_names):
        assert consolidate_cli.run_split(1) is True

    out = capsys.readouterr().out
    assert re.search(r"^NO_SPLIT theme=1 subclusters=2 reason=would_orphan kept=6 orphaned=14 threshold=", out, re.M)
    assert not re.search(r"^SPLIT ", out, re.M)
    assert _theme_rows(db) == before


@pytest.mark.parametrize("orphaned", [6, 7])
def test_split_half_orphaned_boundary(db, capsys, orphaned):
    _seed_theme(db, _two_groups() + _outliers(orphaned))
    before = _theme_rows(db)

    with patch("consolidate_cli.generate_theme_names", _fake_names):
        assert consolidate_cli.run_split(1) is True

    lines = capsys.readouterr().out.splitlines()
    if orphaned == 6:
        assert lines == ["SPLIT theme=1 into=2 kept=6 orphaned=6 threshold=0.50"]
        themes, members = _theme_rows(db)
        assert len(themes) == 2
        assert sorted(row[1] for row in members) == sorted(path for path, _ in _two_groups())
    else:
        assert lines == ["NO_SPLIT theme=1 subclusters=2 reason=would_orphan kept=6 orphaned=7 threshold=0.50"]
        assert _theme_rows(db) == before


def test_split_counts_members_without_vectors_or_notes_as_orphaned(db, capsys):
    _seed_theme(db, _two_groups() + [("empty.md", {}), ("missing.md", {})])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE notes SET tfidf_vector = '' WHERE path = 'empty.md'")
    conn.execute("DELETE FROM notes WHERE path = 'missing.md'")
    conn.commit()
    conn.close()

    with patch("consolidate_cli.generate_theme_names", _fake_names):
        assert consolidate_cli.run_split(1) is True

    assert capsys.readouterr().out.splitlines() == [
        "SPLIT theme=1 into=2 kept=6 orphaned=2 threshold=0.50",
    ]


def test_split_uses_configured_threshold_above_search_cap(db, monkeypatch, capsys):
    _seed_theme(db, _two_groups())
    monkeypatch.setattr(consolidate_cli, "load_config",
                        lambda: {"consolidate_cluster_threshold": 0.97})

    with patch("consolidate_cli.generate_theme_names", _fake_names):
        assert consolidate_cli.run_split(1) is True

    assert capsys.readouterr().out.splitlines() == [
        "SPLIT theme=1 into=2 kept=6 orphaned=0 threshold=0.97",
    ]


def test_split_falls_back_on_haiku_failure(db):
    """Split still produces sub-themes with non-empty fallback names when Haiku fails."""
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO themes (id,name,summary,centroid,note_count,created_date,updated_date,project) "
                 "VALUES (1,'Mixed','s','{}',6,'d','d','proj')")
    grpA = [("a1.md",{"a":1.0}),("a2.md",{"a":1.0}),("a3.md",{"a":1.0})]
    grpB = [("b1.md",{"b":1.0}),("b2.md",{"b":1.0}),("b3.md",{"b":1.0})]
    for path, vec in grpA + grpB:
        conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                     "VALUES (?,'session','proj','t','b',1.0,?)",(path,json.dumps(vec)))
        conn.execute("INSERT INTO theme_members VALUES (1,?,0.9,0.0,'d')",(path,))
    conn.commit(); conn.close()
    with patch("consolidate_cli.generate_theme_names", lambda *a, **k: (None, "haiku_timeout")):
        consolidate_cli.run_split(1)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM themes WHERE id=1").fetchone()[0] == 0  # old gone
    sub_themes = conn.execute("SELECT name FROM themes").fetchall()
    conn.close()
    assert len(sub_themes) == 2  # two sub-themes created
    assert all(row[0] for row in sub_themes)  # all names are non-empty fallbacks


def test_merge_self_is_rejected(db):
    """merge(a, a) must be a no-op: theme and its members must survive intact."""
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO themes (id,name,summary,centroid,note_count,created_date,updated_date,project) "
                 "VALUES (1,'Solo','s','{\"x\":1.0}',2,'d','d','proj')")
    conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                 "VALUES ('m1.md','session','proj','t','b',1.0,'{\"x\":1.0}')")
    conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                 "VALUES ('m2.md','session','proj','t','b',1.0,'{\"y\":1.0}')")
    conn.execute("INSERT INTO theme_members VALUES (1,'m1.md',0.9,0.0,'d')")
    conn.execute("INSERT INTO theme_members VALUES (1,'m2.md',0.9,0.0,'d')")
    conn.commit(); conn.close()
    consolidate_cli.run_merge(1, 1)
    conn = sqlite3.connect(db)
    theme_count = conn.execute("SELECT COUNT(*) FROM themes WHERE id=1").fetchone()[0]
    member_count = conn.execute("SELECT COUNT(*) FROM theme_members WHERE theme_id=1").fetchone()[0]
    conn.close()
    assert theme_count == 1, "theme must still exist after self-merge"
    assert member_count == 2, "theme must still have 2 members after self-merge"


def test_consolidate_refreshes_activation(db):
    """After seeding a 3-note theme, its activation must be > 0.0 (the refresh
    pass ran). Without recompute_activation in run_consolidate it stays 0.0."""
    _seed_notes(db, [("a.md","proj",{"x":1.0}),("b.md","proj",{"x":1.0}),("c.md","proj",{"x":1.0})])
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        consolidate_cli.run_consolidate(full=False)
    conn = sqlite3.connect(db)
    act = conn.execute("SELECT activation FROM themes").fetchone()[0]
    conn.close()
    assert act > 0.0


def test_merge_refreshes_activation(db):
    """After a merge, activation on the surviving theme must be recomputed > 0.0."""
    conn = sqlite3.connect(db)
    for tid, name in [(1,"A"),(2,"B")]:
        conn.execute("INSERT INTO themes (id,name,summary,centroid,note_count,activation,created_date,updated_date,project) "
                     "VALUES (?,?,?,?,?,?,?,?,?)",(tid,name,"s",json.dumps({"x":1.0}),1,0.0,"d","d","proj"))
    today = consolidate_cli._now_iso()[:10]
    conn.execute("INSERT INTO theme_members VALUES (1,'a.md',0.9,0.0,?)", (today,))
    conn.execute("INSERT INTO theme_members VALUES (2,'b.md',0.9,0.0,?)", (today,))
    conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                 "VALUES ('a.md','session','proj','t','b',1.0,?)", (json.dumps({"x":1.0}),))
    conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                 "VALUES ('b.md','session','proj','t','b',1.0,?)", (json.dumps({"y":1.0}),))
    conn.commit(); conn.close()
    consolidate_cli.run_merge(1, 2)
    conn = sqlite3.connect(db)
    act = conn.execute("SELECT activation FROM themes WHERE id=1").fetchone()[0]
    conn.close()
    assert act > 0.0


def test_merge_not_found_prints_marker_no_crash(db, capsys):
    """run_merge on absent theme IDs prints the not-found marker, does not crash,
    and never touches activation (no themes exist)."""
    consolidate_cli.run_merge(99, 100)
    out = capsys.readouterr().out
    assert "ERROR theme(s) not found a=99 b=100" in out
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM themes").fetchone()[0] == 0
    conn.close()


def test_consolidate_rolls_back_on_recompute_failure(db, monkeypatch):
    """A sqlite3.Error inside the seed transaction (raised by recompute_activation)
    must roll back the whole transaction: SystemExit(1) AND zero themes committed."""
    _seed_notes(db, [("a.md","proj",{"x":1.0}),("b.md","proj",{"x":1.0}),("c.md","proj",{"x":1.0})])

    def _boom(*a, **k):
        raise sqlite3.Error("boom")

    monkeypatch.setattr(consolidate_cli.themes, "recompute_activation", _boom)
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        with pytest.raises(SystemExit) as exc:
            consolidate_cli.run_consolidate(full=False)
    assert exc.value.code == 1
    conn = sqlite3.connect(db)
    # create_theme INSERTs happened before recompute_activation in the same
    # transaction; the rollback must undo them — zero themes committed.
    assert conn.execute("SELECT COUNT(*) FROM themes").fetchone()[0] == 0
    conn.close()


def test_split_noop_when_cohesive(db, capsys):
    _seed_theme(db, [(f"{i}.md", {"x": 1.0}) for i in range(6)])
    before = _theme_rows(db)

    with patch("consolidate_cli.generate_theme_names", _fake_names):
        assert consolidate_cli.run_split(1) is True

    assert capsys.readouterr().out.splitlines() == ["NO_SPLIT theme=1 subclusters=0 reason=no_subclusters"]
    assert _theme_rows(db) == before


# ---------------------------------------------------------------------------
# T1: run_stats WARN line fires when note_count STRICTLY exceeds cap
# ---------------------------------------------------------------------------

def test_stats_flags_oversized_theme(db, monkeypatch, capsys):
    """An oversized theme gets a split suggestion with the planned counts."""
    monkeypatch.setattr(consolidate_cli, "load_config",
                        lambda: {"consolidate_max_theme_size": 5})
    _seed_theme(db, _two_groups() + _outliers(1))
    before = _theme_rows(db)

    with patch("consolidate_cli.generate_theme_names") as generate_names:
        consolidate_cli.run_stats()

    lines = capsys.readouterr().out.splitlines()
    assert "WARN theme id=1 has 7 members (>5 soft cap)" in lines
    assert "  -> consider: /consolidate split 1 (kept=6 orphaned=1 threshold=0.50)" in lines
    generate_names.assert_not_called()
    assert _theme_rows(db) == before


@pytest.mark.parametrize("reason, items, expected_line", [
    ("no_subclusters", [(f"{i}.md", {"x": 1.0}) for i in range(6)],
     "  -> no split: one dense topic (reason=no_subclusters)"),
    ("would_orphan", _two_groups() + _outliers(7),
     "  -> no split: a split would leave more than half the members without a theme"
     " (reason=would_orphan kept=6 orphaned=7)"),
])
def test_stats_does_not_suggest_unsplittable_theme(db, monkeypatch, capsys, reason, items,
                                                   expected_line):
    monkeypatch.setattr(consolidate_cli, "load_config",
                        lambda: {"consolidate_max_theme_size": 5})
    _seed_theme(db, items)
    before = _theme_rows(db)

    with patch("consolidate_cli.generate_theme_names") as generate_names:
        consolidate_cli.run_stats()

    out = capsys.readouterr().out
    assert f"WARN theme id=1 has {len(items)} members (>5 soft cap)" in out.splitlines()
    assert expected_line in out.splitlines()
    if reason == "would_orphan":
        assert "one dense topic" not in out
    assert "/consolidate split" not in out
    generate_names.assert_not_called()
    assert _theme_rows(db) == before


# ---------------------------------------------------------------------------
# T2: run_stats stays silent when note_count == cap (strict > boundary)
# ---------------------------------------------------------------------------

def test_stats_silent_at_cap_boundary(tmp_vault, monkeypatch, capsys):
    """No WARN when note_count is exactly at the cap — boundary is strict >."""
    p = str(tmp_vault / "c.db")
    vault_index.ensure_index(str(tmp_vault), ["claude-sessions"], db_path=p)
    monkeypatch.setenv("OBSIDIAN_BRAIN_DB", p)
    monkeypatch.setattr(
        consolidate_cli, "load_config",
        lambda: {"vault_path": str(tmp_vault), "consolidate_max_theme_size": 5},
    )
    conn = sqlite3.connect(p)
    conn.execute(
        "INSERT INTO themes (id,name,summary,centroid,note_count,created_date,updated_date,project) "
        "VALUES (1,'ExactCap','s','{}',5,'d','d','proj')"
    )
    conn.commit(); conn.close()
    consolidate_cli.run_stats()
    out = capsys.readouterr().out
    assert "WARN" not in out


# ---------------------------------------------------------------------------
# T2b: run_stats WARN loop iterates ALL oversized themes, not just the first
# ---------------------------------------------------------------------------

def test_stats_flags_multiple_oversized_themes(db, monkeypatch, capsys):
    """WARN is printed for every oversized theme, not just the first one found."""
    monkeypatch.setattr(consolidate_cli, "load_config",
                        lambda: {"consolidate_max_theme_size": 5})
    _seed_theme(db, _two_groups())
    _seed_theme(db, _two_groups("other-") + _outliers(1), theme_id=2)
    consolidate_cli.run_stats()
    out = capsys.readouterr().out
    assert "WARN theme id=1 has 6 members" in out
    assert "WARN theme id=2 has 7 members" in out
    assert "/consolidate split 1" in out
    assert "/consolidate split 2" in out


# ---------------------------------------------------------------------------
# T3: run_merge(a, a) emits the DISTINCT self-merge message, not not-found
# ---------------------------------------------------------------------------

def test_merge_self_emits_distinct_message(db, capsys):
    """run_merge(1, 1) must say 'cannot merge a theme with itself', NOT 'not found'."""
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO themes (id,name,summary,centroid,note_count,created_date,updated_date,project) "
        "VALUES (1,'Solo','s','{\"x\":1.0}',1,'d','d','proj')"
    )
    conn.execute(
        "INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
        "VALUES ('m1.md','session','proj','t','b',1.0,'{\"x\":1.0}')"
    )
    conn.execute("INSERT INTO theme_members VALUES (1,'m1.md',0.9,0.0,'d')")
    conn.commit(); conn.close()
    consolidate_cli.run_merge(1, 1)
    out = capsys.readouterr().out
    assert "cannot merge a theme with itself" in out
    assert "theme(s) not found" not in out


# --- #460: a direct run dispatches like the skill, or prints usage and exits 2 ---

@pytest.mark.parametrize("argv, expected", [
    ([], ("consolidate", False)),
    (["--full"], ("consolidate", True)),
    (["stats"], ("stats",)),
    (["split", "7"], ("split", 7)),
    (["merge", "3", "4"], ("merge", 3, 4)),
])
def test_main_dispatches_like_the_skill(monkeypatch, argv, expected):
    calls = []
    monkeypatch.setattr(consolidate_cli, "run_consolidate", lambda full=False: calls.append(("consolidate", full)))
    monkeypatch.setattr(consolidate_cli, "run_stats", lambda: calls.append(("stats",)))
    monkeypatch.setattr(consolidate_cli, "run_split", lambda t: calls.append(("split", t)))
    monkeypatch.setattr(consolidate_cli, "run_merge", lambda a, b: calls.append(("merge", a, b)))
    assert consolidate_cli.main(argv) == 0
    assert calls == [expected]


@pytest.mark.parametrize("argv", [["bogus"], ["split"], ["split", "x"], ["merge", "1"],
                                  ["merge", "1", "y"], ["--full", "extra"], ["stats", "1"],
                                  ["split", "1", "2"], ["merge", "1", "2", "3"], ["merge"]])
def test_main_rejects_bad_args_with_usage(monkeypatch, capsys, argv):
    for name in ("run_consolidate", "run_stats", "run_split", "run_merge"):
        monkeypatch.setattr(consolidate_cli, name, lambda *a, **k: pytest.fail("dispatched on bad args"))
    assert consolidate_cli.main(argv) == 2
    assert "usage: consolidate_cli.py" in capsys.readouterr().err


def test_main_config_valueerror_is_not_a_usage_error(monkeypatch):
    def boom(t):
        raise ValueError("bad config value")
    monkeypatch.setattr(consolidate_cli, "run_split", boom)
    with pytest.raises(ValueError, match="bad config value"):
        consolidate_cli.main(["split", "5"])


def test_main_stats_prints_real_output(db, capsys):
    assert consolidate_cli.main(["stats"]) == 0
    out = capsys.readouterr().out
    assert any(l.startswith("UNASSIGNED=") for l in out.splitlines())


def test_direct_run_is_not_a_silent_noop():
    import subprocess
    script = os.path.join(os.path.dirname(__file__), "..", "hooks", "consolidate_cli.py")
    proc = subprocess.run([sys.executable, script, "bogus"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60)
    assert proc.returncode == 2
    assert "usage: consolidate_cli.py" in proc.stderr


@pytest.mark.parametrize("argv, marker", [
    (["split", "99999"], "ERROR theme 99999 not found"),
    (["merge", "99998", "99999"], "ERROR theme(s) not found"),
    (["merge", "5", "5"], "ERROR cannot merge a theme with itself"),
])
def test_main_exits_1_on_error_line(db, capsys, argv, marker):
    # A direct run that prints an ERROR line must not exit 0 (#460 forced-failure run).
    assert consolidate_cli.main(argv) == 1
    assert marker in capsys.readouterr().out


# --- #460: main with the REAL run_merge/run_split (success paths exit 0) ---

def test_main_merge_real_exits_0(db, capsys):
    conn = sqlite3.connect(db)
    for tid, name in [(1, "A"), (2, "B")]:
        conn.execute("INSERT INTO themes (id,name,summary,centroid,note_count,created_date,updated_date,project) "
                     "VALUES (?,?,?,?,?,?,?,?)", (tid, name, "s", json.dumps({"x": 1.0}), 1, "d", "d", "proj"))
    conn.execute("INSERT INTO theme_members VALUES (1,'a.md',0.9,0.0,'2026-01-01')")
    conn.execute("INSERT INTO theme_members VALUES (2,'b.md',0.9,0.0,'2026-01-01')")
    conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                 "VALUES ('a.md','session','proj','t','b',1.0,?)", (json.dumps({"x": 1.0}),))
    conn.execute("INSERT INTO notes (path,type,project,title,body,mtime,tfidf_vector) "
                 "VALUES ('b.md','session','proj','t','b',1.0,?)", (json.dumps({"y": 1.0}),))
    conn.commit(); conn.close()
    assert consolidate_cli.main(["merge", "1", "2"]) == 0
    assert "MERGED" in capsys.readouterr().out


def test_main_split_real_exits_0(db, capsys):
    _seed_theme(db, _two_groups())
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        assert consolidate_cli.main(["split", "1"]) == 0
    assert re.search(r"^SPLIT theme=\d+ into=\d+ kept=\d+ orphaned=\d+ threshold=\d\.\d\d$",
                     capsys.readouterr().out, re.M)


def test_main_split_cohesive_real_exits_0(db, capsys):
    _seed_theme(db, [(f"{i}.md", {"x": 1.0}) for i in range(6)])
    before = _theme_rows(db)
    with patch("consolidate_cli.generate_theme_names", _fake_names):
        assert consolidate_cli.main(["split", "1"]) == 0
    assert "NO_SPLIT" in capsys.readouterr().out
    assert _theme_rows(db) == before


def test_direct_run_valid_command_exits_0(tmp_vault, tmp_path):
    """Subprocess `stats` with HOME and the DB isolated in tmp (never ~/.claude)."""
    import subprocess
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    cfg = home / ".claude" / "obsidian-brain-config.json"
    cfg.write_text(json.dumps({"vault_path": str(tmp_vault)}))
    cfg.chmod(0o600)
    dbp = str(tmp_path / "idx.db")
    vault_index.ensure_index(str(tmp_vault), ["claude-sessions"], db_path=dbp)
    script = os.path.join(os.path.dirname(__file__), "..", "hooks", "consolidate_cli.py")
    env = {**os.environ, "HOME": str(home), "OBSIDIAN_BRAIN_DB": dbp}
    proc = subprocess.run([sys.executable, script, "stats"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60, env=env)
    assert proc.returncode == 0, proc.stderr
    assert any(l.startswith("UNASSIGNED=") for l in proc.stdout.splitlines())
