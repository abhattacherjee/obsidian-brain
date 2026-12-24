# Timeline Day and Week Rollups — Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans. Steps use checkbox syntax for tracking.

**Goal:** `/recall` Step 2c builds the missing day and week Timeline lines in a few capped model calls, and never blocks `/recall` (#548).

**Spec:** `2026-12-01-recall-timeline-design.md` sections 7.2 to 7.7 (wave 1), 9.2 (item 1), 10 (`build`, `forget`), 12, 14, and slice C of `2026-12-02-recall-timeline-issues.md`, in the docs repo. Criteria: the 20 in the #548 issue body, approved as written on 2026-12-24.

**Architecture:** `timeline.build_rollups` takes the project lock, syncs the index, loads leaves and rows, and works out the pending set. It then applies the batching rule, packs prompts by size, runs the calls in threads, and saves each reply in its own short transaction. `timeline_store` holds the only SQL. `timeline._run_llm` is the only place that starts `claude -p`.

## Design rulings

- **Days and weeks only.** Months and quarters get no row, no `pending_since` and no place in the pending count. If they had one, the 3-day wait would fire on every build and batching would never apply. `show` stops counting them too.
- **`PROMPT_VERSION` stays `"t1"`** (shipped in #546; TL-W agreed).
- **One predicate.** `row_state` gains `given_up` (failed 3 times on this fingerprint). The pending set, the build and the view all read it. A given-up line keeps the fallback text but is not counted as pending.
- **Cite ids are numbered across the whole call**, so an id from another period in the same call can be told apart.
- **The deadline is checked before the wave and again as each call starts.** At most 8 calls run at once.
- **A vault path that is missing or not a folder raises** before `ensure_index`, so a bad config cannot empty the index.
- **`needed`** in the result is the size of the pending set when the build starts. **`pending`** is what is left after it.
- **Left for D:** pass-through periods, the given-up digest, child readiness, waves 2 and 3.

## Task 1: Store writers

Delegate: claude — launch-note agent split (coordinator ruling: Claude builds all of #548).

**Files:** `hooks/timeline_store.py`, `tests/test_timeline_store.py`.

- [ ] `save_rows(db_path, project_key, rows)`: insert or replace.
- [ ] `delete_periods(db_path, project_key, periods) -> int`.
- [ ] `mark_pending(db_path, project_key, waiting, missing, today)`: set `pending_since` only where it is NULL. Missing periods get a `pending` row. A failed row with an old fingerprint is reset and keeps its `pending_since`.
- [ ] `clear_pending(db_path, project_key, periods)`.
- [ ] Each one is a single `BEGIN IMMEDIATE` transaction through `vault_index._connect` that rolls back on an error.
- [ ] Tests: replace in place, only the named periods deleted, `pending_since` set once, rollback keeps earlier rows, project scoping.

## Task 2: Build and forget

Delegate: claude — launch-note agent split.

**Files:** `hooks/timeline.py`, `tests/test_timeline_rollup.py`, `tests/test_timeline_reads.py`, `tests/test_timeline_render.py`.

- [ ] `pack(items)`: pure, over `(label, size, newest)`. Largest first, ties by label, first fit, both caps inclusive (12 periods, 24,000 characters). Calls are ordered by newest period.
- [ ] `_block(period, first_id)`: text allowance `min(400, 11880 // n - 24)`, newest 141 entries, header counts.
- [ ] `_parse_reply`: fence, list check, period key, line cleaning (control characters, `[[...]]`, markdown links, `scrub_secrets`, cut at 180), cite check.
- [ ] `_run_llm(prompt, model, timeout) -> (stdout, reason)`: one try, stripped worker folder, `worker_env()`.
- [ ] `build_rollups(db_path, project, today=None, budget=None, max_calls=None, force=False)`.
- [ ] `parse_period(label)` and `forget(db_path, project, label)`: ancestors come from `period_labels`.
- [ ] The runtime guard in `test_timeline_reads.py` runs a build and a `forget`. Writes are allowed only there, and only on `timeline_rollups`.

## Task 3: CLI

Delegate: claude — launch-note agent split.

**Files:** `hooks/timeline_cli.py`, `tests/test_timeline_cli.py`.

- [ ] `build <project> [--budget N] [--max-calls N] [--today D] [--force]` prints one JSON line. `forget <project> <period>`.
- [ ] Exit 0, 1 and 2 are each triggered for both commands. A bad period exits 2 and opens no connection. A held lock makes `forget` exit 1 and delete nothing.

## Task 4: SKILL.md Step 2c

Delegate: claude — launch-note agent split.

**Files:** `skills/recall/SKILL.md`, `tests/test_recall_timeline_skill.py`.

- [ ] Step 2c sits between Step 2 and Step 3. Path A and Path B's completion both point to it.
- [ ] Four status lines, plus one line for a non-zero exit. Version stays 1.8.0 (unreleased).
- [ ] Tests pin whole lines and run the shipped snippet with a fake hooks folder.

## Task 5: Docs

Delegate: claude — the renderer and smoke test live outside the worktree.

**Files:** `docs/architecture/architecture.json`, `docs/architecture/architecture.html`, `CHANGELOG.md`, `README.md`, `CLAUDE.md`.

- [ ] Flow `recall-timeline` gains the build steps; purpose text of `sk-recall`, `timeline`, `timeline-store`, `timeline-cli`. Smoke test `[main]` and `[sparse]`.

## Task 6: Mutations, dry run, live check

Delegate: claude — reads the live index copy; the live check needs its own gate.

- [ ] Every section 14 mutation named in criterion 18, one at a time in a throwaway copy, with `PYTHONDONTWRITEBYTECODE=1`. pytest exit 4 or 5 is an error, not red.
- [ ] Dry run on a scratch copy of the live index with a fake `_run_llm`: wave-1 call counts for obsidian-brain and claude-code-config.
- [ ] Live check (criteria 11 and 17) after its own `--no-ruling` gate resolves. Nothing calls the model before that.

## Failure modes

- **Fail-open paths:** each failure reason in spec 7.5; replies of `null`, `false`, `{}`, `[]`, a string and a list of non-objects; one bad period beside a good one. Each marks the period failed, never `ok`. A missing vault folder raises. Tests in `test_timeline_rollup.py`.
- **Exit codes:** `build` and `forget` 0, 1, 2, each triggered through `main`. A failed model call is exit 0 with `failed` above zero, because `/recall` must go on.
- **Date boundaries:** `forget` on a day in a week that belongs to the next month (2026-09-28 → 2026-10); `2026-W53` valid and `2027-W53` rejected; `pending_since` at 2 and 3 days.
- **Doc counts:** CHANGELOG numbers are the constants in the code.
- **Broken Markdown:** Step 2c must not break the `### Step 3 ` splits; the skill suites run.
- **Unrelated changes:** none planned outside the files above.
- **Inputs:** the vault notes are the source of truth, and `ensure_index` syncs them before leaves are read. Test: a note on disk but not in the index is in the prompt. Config: a bad `timeline_max_calls` or `timeline_lines` raises.
- **Bypass routes:** the cheapest way past `max_calls` is a retry inside `_run_llm`, so a test counts process starts on a timeout (1). A period could escape the attempts cap if its count reset on every run, so a test runs four builds and expects three calls. The entry limit hides sessions past 141; the header must say so, and the fingerprint still covers them.

**Principles:** make-operations-idempotent — the build works out what to do from rows and leaves each time, so a crash between calls loses only that call. model-the-domain — `given_up` is a row state, not a second check beside `failed`. boundary-discipline — replies and the period argument are checked once, where they come in.
