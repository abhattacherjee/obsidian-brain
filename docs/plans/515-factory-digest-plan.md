# #515 Factory digest in `/standup` — plan

Issue: #515 (spec issue 16, claude-code-config spec `docs/plans/2026-11-14-software-factory-phase-1-spec.md`, C8 "Digest").

**User story.** As the person who runs the software factory, I want `/standup` and a twice-daily vault note to show what merged, what is running, what is stuck and what waits on me, with spend against the baseline, so that I can see factory state without asking each session.

## Design

One new stdlib module, `hooks/factory_digest.py`, builds the factory section as Markdown. It reads only files and two read-only commands:

| Field | Source (live, checked 2026-12-02) | Rule |
|---|---|---|
| Merged | `~/.claude/factory/runs.jsonl` rows with `outcome: merged` and `merged_at` in the window | One line per `(repo, pr)`, newest row wins. "by policy" when `policy_verdict == "ALLOW"` and `policy_mode == "act"`, else "by you". Live counts: 2 ALLOW/act rows, the rest HOLD or null |
| Running | `index.json` `runs.items[]` with `state` in `working`, `quiet` | repo, issues, phase |
| Stalled | `runs.items[]` with `state` in `stalled`, `looping`, `ended-turn`, `dead`, `limit`, `unknown` (or any other string) | state shown per item |
| Waiting on you | `runs.items[]` with `state == "at-gate"`, plus `events.escalations[]`, `events.parks[]`, and `stop != "off"` | one line each |
| Spend vs baseline | `factory_spend_cmd` argv + `--days 1 --json` → `totals.total`; baseline `factory_spend_baseline` (USD a day) | `spend $497.69 yesterday vs baseline $289.69 (172%)`. No cmd → `spend unknown (factory_spend_cmd not set)`; error/timeout → `spend unknown (<reason>)`; no baseline → no comparison |
| Lane verdict changes | `factory-metrics.py lanes --json` → `lanes[].next_move.verdict` keyed by `repo/type` vs the state file | `repo/type: old → new`. First run: `first digest: lane verdicts recorded`. New lane: `(new) → v`. Lane gone: not listed |
| metrics stale | `index.sweep.last_ok` older than 3 h (10,800 s, same as `wd_index.SWEEP_STALE_S`), or `lanes --json` `"stale": true` (`age_s`) | `metrics stale <age>` line |
| index stale | `index.ts` older than 360 s (`wd_index.INDEX_STALE_S`), missing, unreadable, or > 60 s in the future | `index stale <age or reason>` line, and Running/Stalled/Waiting print `unknown`: never old numbers as current |

No `index.json` and no `runs.jsonl` → `render` prints nothing and exits 0, so `/standup` on a machine without the factory has no section.

CLI (all exit 0 on data outcomes; 2 on usage errors such as a bad `--now`):
- `factory_digest.py render [--since ISO] [--until ISO] [--now ISO] [--home DIR]` — prints the section. Read-only: never writes the state file. Merged window defaults to the 24 h before `--now`.
- `factory_digest.py write [--now ISO] [--home DIR]` — the timer's entry. Merged window = since the last written digest (state `ts`), else 24 h. Renders, writes the note to `$VAULT/$INSIGHTS_FOLDER/YYYY-MM-DD-factory-digest-HHMM.md` with `obsidian_utils.write_vault_note` (atomic, 0o600), then saves the state file (`~/.claude/obsidian-brain/factory-digest-state.json`, 0o600, temp + rename) with `ts` and the verdict map. State is saved only after the note is written. One `FactoryDigest` line to the hook log per run.
- "Since the last digest" means since the last **written** digest: `/standup`'s `render` reports changes against it without consuming them.

Config keys (all optional): `factory_home` (default `~`, the dir holding `.claude/factory`), `factory_metrics` (default `~/.claude/factory/metrics/scripts/factory-metrics.py`, run with `sys.executable`; a relative path is never run, as in `retro_autosave.py`), `factory_spend_cmd` (argv list, no default), `factory_spend_baseline` (number, no default). Subprocess calls: `stdin=DEVNULL`, `timeout=60`, list argv, no shell.

Timer: `scripts/install-factory-digest.sh` writes `~/Library/LaunchAgents/com.obsidian-brain.factory-digest.plist`, `StartCalendarInterval` 07:10 and 18:10 (after `weekly-focus-sync` at 07:00 and 18:00), `ProgramArguments` = absolute python3 + absolute `hooks/factory_digest.py write`, `PATH=/usr/bin:/bin:/usr/sbin:/sbin`, `HOME` set, log `~/Library/Logs/obsidian-brain/factory-digest.log`. Flags: `--python PATH` (default `command -v python3`), `--plist-dir DIR`, `--dry-run` (print the plist, change nothing), `--uninstall`. `LAUNCHCTL` env names the launchctl binary (tests point it at a stub). It refuses to run from a git worktree path (`git rev-parse --git-common-dir` differs from `--git-dir`), so launchd never points at a worktree. Registration with `registry.py add` is the live-deploy step, not the script (the registry is machine-local).

## Task 1 — `hooks/factory_digest.py` and its tests
Delegate: codex — self-contained new module plus one test file, 2 files, `pytest` check.

Files: `hooks/factory_digest.py`, `tests/test_factory_digest.py`.
Tests (fixtures under `tmp_path`; HOME, index, runs.jsonl, lanes JSON via an injected runner; never the real `~/.claude`, never `gh`, never a network call):
- each section from a fixture index with one item per state; unknown state string → Stalled
- merged: in-window/out-of-window, duplicate rows for one PR, ALLOW+act vs HOLD/shadow/null, corrupt line skipped
- index missing / corrupt / stale (361 s) / future (61 s) → `index stale`, no run lines
- no index and no runs.jsonl → empty output, exit 0
- sweep `last_ok` 3 h + 1 s old → `metrics stale`; lanes `stale: true` → `metrics stale`
- lanes: first run, changed verdict, new lane, runner timeout, non-zero exit, bad JSON → `lane verdicts unknown (<reason>)`
- spend: no cmd, cmd error, timeout, good JSON with and without baseline
- `render` never writes the state file; `write` writes note then state, both 0o600; note write failure leaves state unchanged; a second `write` uses the first's `ts` as the merged window start
- relative `factory_metrics` path is not run
- bad `--now` exits 2

## Task 2 — `scripts/install-factory-digest.sh` and its tests
Delegate: codex — one script plus one test file, `pytest` check, no live launchctl (stub via `LAUNCHCTL`).

Files: `scripts/install-factory-digest.sh`, `tests/test_install_factory_digest.py`.
Tests: `--dry-run` prints a plist that `plutil -lint` (or `plistlib`) parses, with 07:10 and 18:10, absolute python and script paths, launchd PATH; install writes to `--plist-dir` and calls the stub `bootout` then `bootstrap`; `--uninstall` removes it; run from a worktree → exit 1 with a message; relative `--python` → exit 2.

## Task 3 — `/standup` section, docs and architecture
Delegate: claude — skill prose, README, CHANGELOG and `architecture.json` + render; cross-cutting docs.

- `skills/standup/SKILL.md`: new Step 9b runs `python3 "$HOOKS/factory_digest.py" render --since <START>T00:00 --until <END+1>T00:00 < /dev/null` (HOOKS resolved as in Step 12; missing helper → skip). Non-empty output goes into the note body as `## Factory` after Highlights, and is shown in Step 13. Empty output → no section.
- README config keys, CHANGELOG `[Unreleased]`, `architecture.json` component + flow + config keys, re-render, smoke test.

## Live deploy (after merge)
Run `install-factory-digest.sh` from the main checkout, `registry.py add` an entry (`owner: primary`, `survives_reboot: yes`, `restart_command` = the installer), set `factory_spend_cmd` and `factory_spend_baseline: 289.69` (cost-baseline-2026-11.md) in `~/.claude/obsidian-brain-config.json`, run `write` once and read the note.

## Failure modes (self-check classes)
- **Fail-open paths:** stale/missing/corrupt index must not print run counts (tests above). A spend or lanes error prints `unknown`, never `$0` or "no changes". An exception anywhere in `render` prints `factory digest unavailable (<type>)` and exits 0 so `/standup` never breaks.
- **Exit codes:** data outcomes 0, usage 2; installer 0/1/2 — each tested.
- **Date boundaries:** merged window is half-open `[since, until)`, UTC parse of `Z` and offset stamps; test a row exactly at `since` (in) and at `until` (out).
- **Doc counts:** none stated in docs beyond the two timer times; checked against the plist test.
- **Broken Markdown:** `## Factory` heading and bullet lists only; the skill edit inserts Step 9b between Step 9 and Step 10 and re-reads the surrounding lines.
- **Unrelated changes:** diff limited to the files named here.
- **Inputs:** `index.json` (source of truth: Watchdog `rebuild`), `runs.jsonl` (sweep), `lanes --json` (installed `factory-metrics.py` copy), spend cmd (checkout script), config, state file. Stale or missing copy of each → tests above. The installed metrics copy can lag the checkout: the heartbeat checker already reports that (`install-stale`); the digest reads whatever is installed.
- **Bypass routes:** not a gate; n/a.
