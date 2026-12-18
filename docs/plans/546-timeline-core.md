# Recall Timeline Core Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans. Steps use checkbox syntax for tracking.

**Goal:** Provide the read-only, budget-fitted Timeline core for #546.

**Architecture:** Build a calendar tree from indexed session text. Keep cover selection independent of cache rows, and resolve display text only after fitting. Use the vault index for note reads and a dedicated read-only store for rollup rows.

**Tech Stack:** Python standard library, SQLite, pytest.

**Spec:** The final `2026-12-01-recall-timeline-design.md` and slice A of `2026-12-02-recall-timeline-issues.md` in spec-docs, approved in the #546 design relay.

## Global Constraints

- Default to `timeline_enabled: false`, `timeline_lines: 40` and `timeline_max_calls: 8`.
- SQLite reads go through the named readers. Render uses the existing query-only connection and never syncs.
- This slice provides `show` and `status`. Store writers, the brief swap, model calls, zoom and pass-through follow in later slices.
- Use temporary indexes for every test and acceptance run.

## Review Focus

- A summarized note with its Summary heading after character 6000 needs the full-body lookup.
- A failed row for an old fingerprint should count as missing.
- A history entirely dated today needs an overflow line when session count exceeds the budget.
- A case variant of a project must share both session selection and cache rows.
- A failed query must disappear from the brief path while the CLI still signals unexpected errors.

## Task 1: Calendar tree, fit and fingerprints

Delegate: codex — pure tree logic with focused tests.

**Files:** `hooks/timeline.py`, `tests/test_timeline_periods.py`, `tests/test_timeline_cover.py`, `tests/test_timeline_fingerprint.py`.

**Interfaces:** `period_labels(day)`, `build_tree(leaves)`, `fit_cover(tree, budget, today)`, and `needed_periods(cover)`. A leaf carries path, date, summary and leaf text. Period nodes carry a label, level, date range, children, leaves and fingerprint. Overflow carries the omitted nodes so partition coverage remains testable.

- [ ] Write tests for the four Thursday boundaries, both §6.5 examples and both refill budgets. Exercise I1–I5 on dense recent sessions, 15 years, and 41 sessions today with budget 40. Verify exact ancestors for rename, deletion, date change, empty-leaf insertion, summary change and prompt-version change.
- [ ] Run the three tests and confirm the new interfaces are missing.
- [ ] Implement §5 period math and hash inputs, §6 exact fraction search and newest-first refill, and §7.1 needed-set expansion from quarters through months and weeks.
- [ ] Run the three tests and the named cover and fingerprint mutations against a temporary copy.

## Task 2: Indexed reads and cache preservation

Delegate: claude — SQLite schema, connection boundary and rebuild contract.

**Files:** `hooks/vault_index.py`, `hooks/obsidian_utils.py`, `hooks/timeline_store.py`, `tests/test_timeline_store.py`, `tests/test_timeline_reindex.py` and any existing exact rebuild assertions.

**Interfaces:** `same_project(a, b)`, `vault_index.timeline_notes(db_path, kind, names, paths=())`, `timeline_store.load_rows(db_path, project_key)` and the rebuild stats.

- [ ] Test the full §5.3 table, default rebuild preservation, project orphan pruning, case variants and load behavior on absent DB/table.
- [ ] Run the tests and confirm they fail on missing behavior.
- [ ] Add the config keys, project predicate and named note reader. Use the literal `TIMELINE_COLUMNS` allowlist and parameterized SQL. Add the read-only store. Preserve and prune in the existing transaction, using the same project normalization as the timeline.
- [ ] Run both test modules and the reindex and project-matching mutations.

## Task 3: Resolve lines, render and CLI

Delegate: claude — integrates the database boundary with public CLI behavior.

**Files:** `hooks/timeline.py`, `hooks/timeline_cli.py`, `tests/test_timeline_render.py`, `tests/test_timeline_cli.py`, `tests/test_timeline_reads.py`.

**Interfaces:** `render(db_path, project, today=None, budget=None, snapshot_rows=None)`, `run_show`, `run_status` and `main(argv=None)`.

- [ ] Test placeholder and late-heading handling, fresh/stale/failed/missing/pending rows, link and text limits, pending footer, all-empty periods and render degradation. Drive show/status through the CLI for exits 0, 1 and 2. Trace one real seeded read through SQLite's authorizer and verify its positive controls, explicit allowed columns and zero writes.
- [ ] Run the tests and confirm they fail on missing behavior.
- [ ] Implement the leaf text extractor and one entry resolver, then render through the index and store readers. Reuse the strict load path for CLI error reporting. Status counts current-cover states and reports pending age and orphans.
- [ ] Run all Timeline tests and read-boundary mutations. Run show/status with six fixture sessions and a temporary DB early in integration.

## Task 4: Documentation and repository checks

Delegate: claude — updates CLAUDE.md and the architecture artifacts.

**Files:** `README.md`, `CLAUDE.md`, `CHANGELOG.md`, `skills/vault-reindex/SKILL.md`, `docs/architecture/architecture.json`, `docs/architecture/architecture.html`.

- [ ] Add table reporting, the full-rebuild warning, the three architecture components and the CLI key-files entry. Regenerate the architecture viewer.
- [ ] Run the architecture smoke test for both input sets. Check the skill snippets and read surrounding Markdown after table edits.
- [ ] Run `./scripts/commit-preflight.sh` at the staged tree and require at least 90% coverage before committing. Run the acceptance self-check before review.

## Failure modes

- Fail-open paths — test disabled Timeline, fewer than six sessions, missing DB/table and unexpected read errors.
- Exit codes — assert CLI success and empty output at 0, unexpected errors at 1 and bad subcommands, dates or budgets at 2.
- Date boundaries — test Thursday assignment around month and year edges and 41 same-day sessions.
- Doc counts — derive fixture and table counts from the staged schema and tests.
- Broken Markdown — inspect the lines around reindex tables and render both architecture inputs.
- Unrelated changes — inspect the staged diff for brief integration, writers or model calls.
- Inputs — the existing user config, explicit SQLite index and caller-supplied snapshot rows are authoritative. Test missing settings, cache loss and an unindexed disk note. Review and implementation use the approved spec and dispatch scope.
- Bypass routes — nested and quoted SQL can evade a text search. Install a SQLite authorizer and require real note reads as a positive control. A same-day overflow, singleton periods and snapshot rows exercise what the line count includes and excludes.
- Principles — foundational-thinking and model-the-domain use a calendar tree and an explicit cache state; boundary-discipline keeps CLI errors and brief degradation at their entry points; make-operations-idempotent prunes from the current index in one transaction; test-behavior-not-implementation checks real query effects and exact fixture output.
