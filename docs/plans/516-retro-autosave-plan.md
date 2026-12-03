# #516 Retro auto-save at merge — plan

Issue: abhattacherjee/obsidian-brain#516. Spec: claude-code-config `docs/plans/2026-11-14-software-factory-phase-1-spec.md` C8 + issue 17. Rule: claude-code-config#708.

## Design (decided in Phase 1)

- `/retro --ship` is the only trigger. Plain `/retro` (and any run without the metrics script) behaves exactly as today. ship's Phase 10 line changes to `/retro --ship` in a companion claude-code-config PR after this merges (one line, `skills/ship-issue/SKILL.md`; peer session claude-code-config-788 confirmed no text conflict).
- New CLI `hooks/retro_autosave.py decide` prints one JSON line `{"mode": "auto"|"ask", "reason": ..., "n": int|null, "stamps": int|null}` and exits 0. Every error gives `ask`.
  - Reads `factory-metrics.py retro-gates --since <now-60d date> --json` (default path `~/.claude/factory/metrics/scripts/factory-metrics.py`; config key `retro_autosave_metrics` overrides). Subprocess with stdin closed and a 15 s timeout. Measured: 0.12 s live.
  - Compares integers `gates.save.stamps` and `gates.save.n` (never the rounded `rate`): `n` and `stamps` must be `int` and not `bool`, `0 <= stamps <= n`.
  - `n < 100` → ask, latch off (`too-few`). `stamps*100 >= 95*n` → auto, latch on (`rate-high`). `stamps*100 < 90*n` → ask, latch off (`rate-low`). Otherwise (90% ≤ rate < 95%) → keep the latch (`hold-auto` / `hold-ask`); no latch file = off.
  - Latch: `~/.claude/obsidian-brain/retro-autosave-state.json`, dir 0o700, file 0o600, temp + rename. A corrupt or unreadable latch reads as off. An error reading metrics leaves the latch unchanged.
  - One `RetroAutosave mode=... reason=... n=... stamps=...` line per decision via `obsidian_utils.append_event_log`.
- SKILL.md (`skills/retro/SKILL.md`):
  - Step 1: `--ship` in the args → run `decide`, print its line, keep `MODE`. No `--ship` → `MODE=ask`, no call.
  - Step 6: `MODE=auto` → do not print the preview and do not ask; go to Step 7. Discovery errors still print. (Probe: retro-gates.py ignores an auto save with no preview, and still counts a prompted save — checked with `_parse_transcript` on three fixture transcripts.)
  - Step 7.5 step 3: `MODE=auto` → search open issues before each filing, file as proposed with no question, except items that add a hook, a `CLAUDE.md`/`AGENTS.md` or global rule, or a `settings.json` change: those still go through `AskUserQuestion`. Every item is still traced; the gate is unchanged.
  - Step 7.6 runs in both modes (queues the note's items for `/lessons`).
  - Step 8: `MODE=auto` → the confirmation says it was saved without a prompt and gives the decide reason, n and stamps, plus the path.

## Task 1: `hooks/retro_autosave.py` + tests

Delegate: codex — self-contained new module + new test file, 2 files, one pytest command checks it.

Files: `hooks/retro_autosave.py`, `tests/test_retro_autosave.py`.
API: `decide(metrics_path: Path, state_path: Path, now: datetime, runner=subprocess.run) -> dict`; `main(argv) -> int`; CLI `decide [--metrics PATH] [--state PATH] [--now ISO]`. argparse usage error exits 2; `decide` always exits 0.
Tests (fake metrics script written into tmp_path, injected `now`, temp HOME, never real `~/.claude/factory`):
- thresholds: 95/100 exact → auto; 94/100 with latch off → ask hold; 94/100 with latch on → auto hold; 90/100 exact → hold (not below); 89/100 → ask and latch cleared; n=99 stamps=99 → ask too-few and latch cleared; n=100 stamps=95 → auto; 9496/10000 (rate rounds to 0.950) → not auto from latch off.
- bad input → ask, exit 0, latch unchanged: missing script, non-zero exit, timeout, garbage stdout, JSON not an object, missing `gates`/`save`, `rate: null` at n=0, n/stamps as bool, str, float, NaN-ish, negative, stamps > n.
- latch: corrupt JSON → off; written 0o600 in a 0o700 dir; atomic (no temp file left).
- config key `retro_autosave_metrics` used when `--metrics` absent; default path under HOME.
- `--since` passed is now minus 60 days as `YYYY-MM-DD`.
- one `RetroAutosave` log line per decision.
Check: `python3 -m pytest tests/test_retro_autosave.py -q`

## Task 2: retro SKILL.md auto path + contract tests

Delegate: claude — prompt-text change whose correctness is judged by reading the skill flow; plus contract tests on the text.

Files: `skills/retro/SKILL.md`, `tests/test_retro_autosave_skill_contract.py`.
Contract tests: Step 1 runs `retro_autosave.py decide` only under `--ship`; Step 6 auto skips preview and prompt; Step 7.5 auto names the three ask-anyway kinds (hook, CLAUDE.md/global rule, settings.json) and the open-issue search; the gate arm/clear blocks are unchanged; Step 7.6 has no MODE condition; existing shell-block tests (`test_skill_shell_blocks.py`, `test_skill_snippets.py`) still pass on the new block.

## Task 3: `/lessons` queue evidence (criterion 3)

Delegate: codex — one test file, fixture vault, one pytest command.

File: `tests/test_retro_autosave_lessons.py`. Write a retro note shaped like the auto path's output (traced items: issue, memory, skipped) into a fixture vault, run `lessons_corpus.load_items` and assert every Process Improvements item is present with its trace. Plus run `retro_rollup.py update --note <note>` with the Haiku verifier stubbed (as `tests/test_retro_rollup.py` does) and assert the note's items reach `lessons-state.json`.
Check: `python3 -m pytest tests/test_retro_autosave_lessons.py -q`

## Task 4: docs, architecture, CHANGELOG

Delegate: claude — architecture.json + re-render + smoke test need the skill scripts outside the repo.

Files: `docs/architecture/architecture.json`, `docs/architecture/architecture.html`, `CHANGELOG.md` ([Unreleased]; peer #356 also edits it), `CLAUDE.md` key-files list if it lists hooks CLIs (check).

## Criterion 4 (no code change)

`obsidian_retro_gate.py` is not edited. Evidence: forced failure of every exit path with `$?` checked: import failure (lines 46–49, via a broken `obsidian_utils` on a temp sys.path copy), capture worker, non-JSON stdin, non-object JSON, Codex host, empty session id, no sentinel, `stop_hook_active`, stale sentinel, fresh sentinel (block JSON), exception inside. Existing `tests/test_retro_gate.py` covers most; add the missing ones there.

## Failure modes

1. Fail-open paths: every metrics error must give `ask`, never `auto` (tests in Task 1 list). A missing latch must read as off. Skill: no `--ship` → no decide call → `ask`.
2. Exit codes: `decide` exits 0 with a mode on every data error (by design: the caller reads `mode`); argparse errors exit 2; a crash inside `main` is caught → prints ask, exits 0. Test each.
3. Date boundaries: `--since` = now − 60 days across a month/year end (test with now=2027-01-15 → 2026-11-16) and a naive `--now` refused (exit 2).
4. Doc counts: CHANGELOG and PR body numbers (512 retros, 99.4%) come from the live command output in this run; re-measure at Phase 7.
5. Broken Markdown: CHANGELOG entry inside [Unreleased] block; SKILL.md step lists stay contiguous (contract test reads sections).
6. Unrelated changes: none planned; check `git diff --diff-filter=D`.
7. Inputs: reads the installed metrics copy `~/.claude/factory/metrics/scripts/factory-metrics.py` (source of truth: claude-code-config `scripts/factory-metrics.py`, deployed by its sweep install); reads `~/.claude/obsidian-brain-config.json` key `retro_autosave_metrics`; reads/writes the latch. Missing copy → ask (tested); a stale copy that lacks `retro-gates` → non-zero exit → ask (tested via fake script exiting 2).

### Bypass routes (this changes a gate)

- Cheapest pass: a metrics script that prints `{"gates":{"save":{"n":100,"stamps":100}}}`. The path is the user's own config or the deployed copy; no repo input can set it. Test: `--metrics` relative path refused; config value must be absolute after `expanduser`.
- Rounded rate: decide never reads `rate` (test 9496/10000).
- Latch forged to on with rate 90–95%: the latch only holds inside the band; below 90% or n<100 clears it (tests).
- Skill-side bypass: the model could skip `decide` and treat `--ship` as auto. Contract test requires Step 6's auto branch to name `mode` from `decide` output, and the Step 8 line to print the decide reason, so a skipped call is visible.
- Filing exception: a risky item filed without a question. Prompt rule only; contract test pins the three kinds in the text. Not machine-enforced — say so at Phase 7.
