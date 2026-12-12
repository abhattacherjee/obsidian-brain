# #561 — /retro: one hooks resolver instead of nine

Issue: abhattacherjee/obsidian-brain#561. Spike: claude-code-config#987.

## Goal

`skills/retro/SKILL.md` holds 9 copies of `def _ob_hooks()` (8,558 chars). Replace them with one
helper, `hooks/ob_hooks_path.py`, without changing which hooks directory `/retro` uses.
The file is 48,976 chars on `origin/develop` (44056fb); the target is at most 41,976.

## Design

- **Helper.** `hooks/ob_hooks_path.py` holds `_ob_hooks()` byte-for-byte as the drift test's
  FORM_A body: directory-source marketplace `installLocation/hooks` first (sentinel
  `obsidian_utils.py`), then the newest numeric `~/.claude/plugins/cache/*/obsidian-brain/<ver>/hooks`,
  else the bare relative `hooks`. Run as a script, it prints that path. Stdlib only.
- **Bootstrap (Step 1).** `<SKILL_DIR>` is the directory this `SKILL.md` was loaded from (Claude
  Code prints it as "Base directory for this skill"). Step 1 loads the helper with
  `runpy.run_path(sys.argv[1])` and passes `'<SKILL_DIR>/../../hooks/ob_hooks_path.py'` as an
  argument. The path is never interpolated into Python, and there is no `$(...)` (#518/#521). The
  helper then resolves exactly as before. Only the helper's own location comes from the base dir.
  Step 1 prints `HOOKS=<path>` next to `VAULT=` etc.; the steps below call it `<HOOKS>`.
- **The 8 later sites.**
  - `print(_ob_hooks())` sites (Steps 1b, 7 write, 7.5 items, 7.5 apply, 7.6): `HOOKS=$(python3 -c "...")`
    becomes `HOOKS='<HOOKS>'`. The `test -f "$HOOKS/..."` guards stay unchanged.
  - `sys.path.insert(0, _ob_hooks())` sites (Steps 3a, 7 arm-gate, 7.5 clear): the command gets an
    `OB_HOOKS='<HOOKS>' ` prefix. The def is removed, and the tail becomes
    `sys.path.insert(0, os.environ["OB_HOOKS"])`. The `import glob, json, os, re, sys` line stays,
    because the code after it uses `re`/`json`/`glob`.
  - The bare `hooks` fallback keeps working: every block starts with `cd '<REPO_ROOT>'`, so a
    relative `hooks` resolves exactly as before.
- **Known difference.** Resolution happens once, in Step 1, instead of at every site. A plugin
  update during one retro used to switch sites partway through; now the whole run uses one tree.
- Prose that described the inline resolver (Step 7's `HOOKS=` paragraph) now points at `<HOOKS>`
  from Step 1.
- **Overlap.** Draft PR #419 (feature/272-codex-parity, idle since 2026-11-29) rewrites this file and
  the drift test. We do not touch #419; on rebase it keeps its own side. Noted in the PR body.

## Tasks

## Task 1 — helper and its differential test
Delegate: codex — self-contained new module plus a new test file, 2 files, one pytest command.
- Create `hooks/ob_hooks_path.py`: module docstring, `import glob, json, os, re, sys`, `_ob_hooks()`
  copied verbatim from FORM_A in `tests/test_hooks_resolver_drift.py`, and
  `if __name__ == "__main__": print(_ob_hooks())`.
- Create `tests/test_ob_hooks_path.py`:
  - Byte identity: the helper's `def _ob_hooks` … `return max(...)` text equals FORM_A's def block.
  - Differential: for each fake layout under `tmp_path`, with `HOME` monkeypatched, run both the old
    inline block (FORM_A text, exec'd, with tail `print(_ob_hooks())`) and the helper
    (`subprocess.run([sys.executable, helper], cwd=tmp_path, env=...)`), and also
    `runpy.run_path(helper)["_ob_hooks"]()`. Assert all three are equal. Layouts: directory
    source with sentinel; directory source without sentinel; github source whose clone has the
    sentinel; relative `installLocation`; cache only, with versions 3.9.0 and 3.10.0; non-numeric
    version dirs only (`dev`, `3.10.0-rc1`); missing `known_marketplaces.json`; malformed JSON;
    nothing at all (expects the bare `hooks`); directory source plus a newer cache (directory wins).
  - Bootstrap ≠ resolved: copy the helper into a fake cache tree `cache/m/obsidian-brain/3.1.0/hooks/`,
    register a directory-source checkout elsewhere, run the copy, and assert it prints the
    checkout's hooks path (equal to the old inline block), not its own directory.
  - `runpy.run_path` does not print (the `__main__` guard).
- Check: `python3 -m pytest tests/test_ob_hooks_path.py -q -p no:cacheprovider`

## Task 2 — retro shape tests that pass on develop (frozen data)
Delegate: codex — one new test file; data frozen from origin/develop's file; one pytest command.
- Create `tests/test_retro_skill_shape.py` with only the tests that pass before the edit:
  - `test_step_order`: the ordered list of `### Step ...` headings equals a frozen list copied from
    origin/develop.
  - `test_no_references_dir`: `skills/retro/references` does not exist.
  - `test_stop_and_do_not_phrases_kept`: a frozen tuple of every sentence or clause in the
    origin/develop body that holds "Stop", "stop here", "Do not", "do not", "Never", "never" or
    "NOT", copied as exact substrings. Each is still `in` the body. Leave out only a phrase inside
    a resolver block or the Step 7 resolver paragraph, and say why in a comment.
- Check: `python3 -m pytest tests/test_retro_skill_shape.py -q -p no:cacheprovider`

## Task 3 — rewrite the nine sites
Delegate: codex — 3 files (SKILL.md, drift test, shape test); one pytest command.
- Apply the Design to `skills/retro/SKILL.md`. Add one sentence to Step 1: if `<HOOKS>` is lost
  (for example after a compaction), run Step 1 again.
- `tests/test_hooks_resolver_drift.py`: change only `FORM_A: 59` to `55`, `FORM_B: 21` to `16`,
  `EXPECTED_SITE_COUNT = 86` to `77`, plus one `# #561:` comment line. Numbers measured with
  `_resolver_sites()` on origin/develop (retro: 4 FORM_A + 5 FORM_B). Any other change to that file
  is a stop.
- `tests/test_retro_skill_shape.py`: add only (the existing frozen lists stay byte-identical):
  - `test_no_inline_resolver`: `"def _ob_hooks"` not in the body, and no
    `known_marketplaces.json` literal in the body.
  - `test_char_cap`: `len(text) <= 41_976` (chars, read as UTF-8; 48,976 - 7,000).
  - `test_helper_bootstrap`: the body names `ob_hooks_path.py` with `runpy.run_path(sys.argv[1])`,
    and no line holding `$(` also holds `git`.
- Check: the 21 retro-related test files listed in the scratchpad's `retro-tests.txt`, plus
  `tests/test_retro_skill_shape.py tests/test_ob_hooks_path.py` (2,885 passed and 3 skipped on develop).

## Task 4 — architecture, CHANGELOG
Delegate: claude — the render and smoke scripts live outside the worktree (`~/.claude/skills-archive`).
- `docs/architecture/architecture.json`: add the `ob_hooks_path.py` support module; bump `lastUpdated`.
  Re-render and smoke-test as CLAUDE.md says.
- `CHANGELOG.md` `[Unreleased]` → `### Changed` entry.

## Failure modes
- **Fail-open paths:** missing marketplace file, malformed JSON and relative `installLocation` must
  give the same answer as the old block (Task 1 differential). An unresolvable `<SKILL_DIR>` makes
  Step 1 fail loudly (`runpy` raises), never silently use `hooks`.
- **Exit codes:** the `test -f` guards keep their `exit 1` / `exit 0` (7.6) shapes. Task 2's phrase test
  pins their text.
- **Date boundaries:** n/a (no dates).
- **Doc counts:** drift counts come from the file (Task 3). The char cap counts chars, not bytes
  (`wc -c` gives 49,184 bytes).
- **Broken Markdown:** fences in the edited steps must stay balanced. Task 2 checks heading order.
  After Task 3, re-read every edited site with ±3 lines (#726: a past trim ate a newline).
- **Unrelated changes:** the diff touches only the resolver lines, Step 1's bootstrap and the Step 7
  resolver paragraph. Check with `git diff --stat` and a read of the whole diff.
- **Inputs:** `known_marketplaces.json` and the plugin cache (live copy: the machine; test copy:
  fake `HOME` trees), plus `skills/retro/SKILL.md` on origin/develop as the frozen source for
  Task 2's lists. A stale copy shows up as a phrase-test failure.
- **Bypass routes (the char-cap and no-def tests are gates):** renaming the function (`def _obh`)
  passes `no def _ob_hooks`, so `test_no_inline_resolver` also asserts that no
  `known_marketplaces.json` literal appears in the body. A cap passed by deleting step text is
  caught by the phrase and order tests.

## Principles
none — the design is fixed by the criteria (one helper, no step moves); this is a mechanical dedupe.

## AC5 (dry run)
- **Before:** the `##` headings of a retro note already saved by a past `/retro --ship` (picked from
  the vault, with its session id).
- **After:** a fresh Sonnet subagent follows the worktree's `SKILL.md` end to end for that session
  id, with `<SKILL_DIR>` = the worktree's `skills/retro`. Containment: the note goes to a scratch
  vault folder; it files no issues (every item is traced `skipped`); the gate is armed and cleared
  under a fake session id, never the live one; Step 7.6 is not queued (it rewrites real lesson
  notes). It runs every one of the nine edited blocks at least once, and names any it stubs.
- Compare the headings, and quote both lists in the PR body.
