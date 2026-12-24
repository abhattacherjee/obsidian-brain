# Recall Timeline in the Context Brief — Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans. Steps use checkbox syntax for tracking.

**Goal:** `build_context_brief` shows the Timeline in place of the `### Recent Session History` table when it renders, and the table exactly as today when it does not (#547).

**Architecture:** The history loop keeps running. It still sets `most_recent_snaps` and now also builds `snapshot_rows`, a dict from session basename to ready-made `  - ↳ HH:MM:SS <summary[:80]>` lines. After `ensure_index`, a fail-open `_timeline_section(db_path, project, snapshot_rows)` imports `timeline` lazily and returns `timeline.render(...)`, or `""` on any exception or when no index path exists. Non-empty text replaces the table; `""` keeps the table code path unchanged.

**Spec:** `2026-12-01-recall-timeline-design.md` sections 8.1, 8.2, 9.1, 9.2 (items 2, 4, 5) and 14, and slice B of `2026-12-02-recall-timeline-issues.md`, in the docs repo. Criteria: the 10 in the #547 issue body, approved as written on 2026-12-24 (relay 6dac4a20).

## Global Constraints

- `timeline_enabled` stays `false` by default. Tests point `obsidian_utils._CONFIG_PATH` at a temp config with `timeline_enabled: true` (the path is bound at import, so a temp HOME alone does not reach it).
- No model call, no Step 2c, no zoom.
- Snapshot rows keep today's text: `↳ ` + `HH:MM:SS` (or `--:--:--`) + the summary cut to 80 characters. Only the line shape changes (a nested bullet in the timeline, a table row in the table).
- The table, the manifest, open-item detection and insight ranking are byte-identical when the timeline is `""`.

## Task 1: Brief swap and its tests

Delegate: codex — one source file and one new test file, with a pytest check.

**Files:** `hooks/obsidian_utils.py`, `tests/test_recall_timeline_brief.py`.

- [ ] Before editing `hooks/obsidian_utils.py`, build the fixture below and record the current `<<<OB_CONTEXT_BRIEF>>>` section for the 5-session vault as a literal in the test (the byte-for-byte baseline).
- [ ] Fixture: a vault with 6 `claude-session` notes for one project on 6 distinct dates, each `status: summarized` with a `## Summary` paragraph, `session_id`, `duration_minutes` and `git_branch`; the newest has 3 `claude-snapshot` notes (`-snapshot-HHMMSS.md`, same `session_id`). A 5-session variant drops the oldest. An isolated DB via `OBSIDIAN_BRAIN_DB` (conftest sets it).
- [ ] Tests, all through `build_context_brief`:
  - 6 sessions, enabled: the brief section ends with a `### Timeline` block, holds no `### Recent Session History`, and has at most `timeline_lines` period lines (lines starting `- ` at column 0).
  - 5 sessions enabled, 6 sessions disabled, 6 sessions with `timeline.render` patched to raise: each brief section equals the baseline table output byte-for-byte (the 6-session cases against a 6-session baseline literal captured the same way).
  - The manifest lines `full_session_*`, `summary_session_*`, `snapshot_count` and every `snapshot:` line are identical across all four cases.
  - The newest session's 3 snapshot rows appear directly under its session line with today's text; with `timeline_lines: 6` and 3 snapshots, the timeline still has 6 period lines.
  - `access_log` row count after the brief is the same with the timeline enabled and disabled.
  - `_timeline_section` returns `""` when `import timeline` fails (patch `sys.modules["timeline"] = None`).
- [ ] Implement: init `db_path = None` before the index block; in the history loop add `snapshot_rows.setdefault(Path(fname).stem, []).append(f"  - ↳ {hhmmss_pretty} {snap_title}")` next to the table row; add `_timeline_section`; emit the timeline or the table; replace the three inline project comparisons in `build_context_brief` with `same_project()`.
- [ ] Check: `python3 -m pytest tests/test_recall_timeline_brief.py tests/test_snapshot_recall.py tests/test_timeline_render.py -q`.

## Task 2: SKILL.md Step 3 and its contract test

Delegate: codex — one skill file and one new test file, with a pytest check.

**Files:** `skills/recall/SKILL.md`, `tests/test_recall_timeline_skill.py`.

- [ ] Step 3 presentation: if the brief contains `### Timeline`, print that section verbatim (no paraphrase, no re-order, snapshot rows included); if it contains `### Recent Session History`, do what the skill says today. The `snapshot:` manifest instruction stays.
- [ ] Edge cases: add "Fewer than 6 sessions: the history table is shown, not the timeline."; the "Very large vault" line no longer says history reads are limited to the 5 newest sessions.
- [ ] Frontmatter description mentions the Timeline; version 1.7.0 → 1.8.0.
- [ ] Test (Step 3 part only): Step 3 names both headings and says "verbatim" for the timeline; the fewer-than-6 edge case is listed.
- [ ] Check: `python3 -m pytest tests/test_recall_timeline_skill.py tests/test_skill_snippets.py tests/test_skill_shell_blocks.py tests/test_skill_worktree_isolation.py tests/test_index_skill_snippets_run.py -q`.

## Task 3: Docs

Delegate: claude — the renderer and smoke test live outside the worktree.

**Files:** `docs/architecture/architecture.json`, `docs/architecture/architecture.html`, `CHANGELOG.md`, `README.md`.

- [ ] `build-context-brief` and `sk-recall` purpose text; `lastUpdated`; re-render; smoke test `[main]` and `[sparse]`.
- [ ] CHANGELOG `[Unreleased]` entry; README `/recall` section says the timeline replaces the table when enabled.

## Task 4: Mutations and live measurement

Delegate: claude — reads the live vault and copies the live index.

- [ ] Spec 14 mutations, each on a temp copy, each named test red: drop the table `else` branch; emit both; skip the history loop when the timeline renders; count snapshot rows as period lines (in `timeline.show`).
- [ ] C7: copy the live index to the scratchpad, point `OBSIDIAN_BRAIN_DB` at the copy, patch `_CONFIG_PATH` to a temp config with `timeline_enabled: true`, run `build_context_brief` for obsidian-brain and claude-code-config, record bytes and lines of the brief and of the timeline; compare with the spike's 10,112 and 8,834 bytes. No live config or DB write.

## Failure modes

- **Fail-open paths:** `import timeline` fails, `render` raises, `ensure_index` failed (`db_path` is `None`), flag off, fewer than 6 sessions, missing table → table path. Tests: import-failure, raising render, disabled, 5 sessions. `ensure_index` failure is covered by the `db_path is None` guard and one test that patches `ensure_index` to raise `sqlite3.Error`.
- **Exit codes:** none; no CLI added.
- **Date boundaries:** none new; `render` gets no `today` from the brief, as the spec says. Fixture dates are fixed and distinct, and `fit_cover` with 6 leaves fits any budget ≥ 6, so the test does not depend on today's date for the line count.
- **Doc counts:** CHANGELOG and README state no counts beyond the spec's measured bytes, which come from the Task 4 run.
- **Broken Markdown:** SKILL.md edit stays inside Step 3 and Edge Cases; the skill suites run.
- **Unrelated changes:** only the three `same_project` swaps outside the swap itself; no change to the table text, manifest or open items.
- **Inputs:** session notes on disk (the source of truth for the table) and the vault index (for the timeline, synced by the brief's own `ensure_index`). A note on disk but not yet indexed is impossible here because `ensure_index` runs first; a stale copy of the index is the case the existing `test_timeline_render` spy covers.
- **Bypass routes:** the "table kept" guard can pass with a test that never enables the flag; the 6-session enabled test must see `### Timeline`, which positive-controls the fixture. The baseline literal must come from the unchanged code, so the Task 4 mutation "emit both" and a run of the 5-session test against `origin/develop`'s `obsidian_utils.py` both check it.

**Principles:** test-behavior-not-implementation — the byte-for-byte check compares against a literal captured from the unchanged code, not against output of the code under test. boundary-discipline — one fail-open wrapper at the import boundary; no re-checks inside.
