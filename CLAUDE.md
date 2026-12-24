# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Obsidian Brain is a Claude Code plugin that turns an Obsidian vault into a persistent knowledge base across sessions. It auto-logs sessions, captures curated knowledge, and enables project-scoped context resume via structured markdown notes.

**Integration pattern:** Direct filesystem writes only — no MCP server, no REST API, no Obsidian plugins required (except Dataview for dashboards).

## Development Commands

There is no build step or linter. This is a Python (stdlib only) + Markdown plugin with a pytest suite and a 90% coverage gate. Run `./scripts/commit-preflight.sh` before committing. Individual checks include:

```bash
# Verify hook registration is valid JSON
python3 -c "import json; json.load(open('hooks/hooks.json'))"

# Verify plugin manifest
python3 -c "import json; json.load(open('.claude-plugin/plugin.json'))"

# Test a hook script directly (requires config at ~/.claude/obsidian-brain-config.json)
python3 hooks/obsidian_session_log.py
python3 hooks/obsidian_session_hint.py
python3 hooks/obsidian_context_snapshot.py
```

## Architecture

### Two execution modes

1. **Hooks (auto-running Python scripts)** — Triggered by Claude Code lifecycle events. Registered in `hooks/hooks.json`. Must exit 0, use only Python stdlib, and write atomically (temp file + rename).
2. **Skills (prompt-based procedures)** — Each `skills/*/SKILL.md` is a step-by-step prompt that Claude Code follows. No code files — skills use standard CC tools (Bash, Read, Write, Grep). Changes to SKILL.md directly change skill behavior.

### Key files

- `hooks/obsidian_utils.py` — Shared utility module used by the lifecycle hooks. Contains transcript parsing, metadata extraction, summarization (shells out to `claude -p --model haiku`), and atomic vault writes.
- `hooks/obsidian_session_log.py` — SessionEnd: writes raw session note immediately (AI summarization deferred to `/recall`), and appends a structured outcome line to `~/.claude/obsidian-brain-hook.log` for every exit path.
- `hooks/obsidian_session_hint.py` — SessionStart: injects last-session context hint for the current project.
- `hooks/obsidian_context_snapshot.py` — PreCompact: saves context snapshot before compression.
- `hooks/retro_rollup.py` — retro lessons CLI (`update`, `rebuild`, `refresh-tracking`, `report`, `backfill`, `match`). It uses `hooks/lessons_corpus.py` (items, TF-IDF candidates), `hooks/lessons_verify.py` (Haiku verifier, SQLite verdict cache), `hooks/lessons_group.py` (star lessons, ids, tracking, buckets), `hooks/lessons_match.py` (issue, memory and rule documents, TF-IDF ranking and the Haiku gate that match an untracked lesson to existing tracking, #473) and `hooks/lessons_notes.py` (lesson notes, report). State lives in `~/.claude/obsidian-brain/` (`lessons-state.json`, `lessons-verdicts.db`); `retired.json` (merged and split lesson ids) sits beside the lesson notes in `<insights_folder>/lessons/`.
- `hooks/timeline.py` — Builds and renders the session timeline, and writes its day and week rollups (`build_rollups`; `_run_llm` is the only place it starts `claude -p`). `hooks/timeline_store.py` is the only timeline code that reads or writes the rollup table, and `hooks/timeline_cli.py` provides `show`, `status`, `build` and `forget`.
- `templates/` — Markdown templates for each note type (session, insight, decision, error-fix, snapshot, imported-session).
- `dashboards/` — Dataview query templates installed to the user's vault.

### Data flow

Sessions are logged with a **write-first pattern**: the raw note (with conversation excerpts, tool usage, metadata) is always saved to the vault immediately. AI summarization is deferred entirely: notes are written in raw form and upgraded by `/recall` on demand.

Structured outcome telemetry is appended to `~/.claude/obsidian-brain-hook.log` for every SessionEnd exit path (success, all skip reasons, write failure, exception) and every SessionStart bootstrap event; `retro_rollup.py` also appends one `LessonsRollup` line per `update`, `rebuild`, `match` and `refresh-tracking` run, and a Timeline build that gets past the skip checks appends one `Timeline` line. The log uses one line per event with grep-friendly `key=value` fields, rotates at 100 KB to `obsidian-brain-hook.log.1`, and is the primary diagnostic surface for sessions that did not produce a vault note. Inspect with `awk '/SessionEnd/ {print $5}' ~/.claude/obsidian-brain-hook.log | sort | uniq -c` for a SessionEnd outcome distribution.

### Configuration

Machine-local config at `~/.claude/obsidian-brain-config.json` (outside the vault, outside this repo). Created by `/obsidian-setup`. Contains vault path, folder names, filtering thresholds, and feature flags.

### Tag convention

All frontmatter tags use the `claude/` prefix: `claude/session`, `claude/insight`, `claude/decision`, `claude/error-fix`, `claude/snapshot`, `claude/imported`, `claude/standup`, `claude/retro`, `claude/lesson`, `claude/project/<name>`, `claude/topic/<topic>`, `claude/auto`.

### Keeping the architecture page current

`docs/architecture/architecture.json` is the canonical, machine-readable architecture of this plugin (rendered to `docs/architecture/architecture.html`). It is consumed by future agents, so it must not drift from the code.

**Whenever a change adds, removes, or renames a hook, skill, vault-doctor check, CLI/support module, datastore, env var, or alters a data flow, update the architecture artifacts in the same PR:**

- Edit `docs/architecture/architecture.json` (layers / components / flows / types / environment), keeping `lastUpdated` set to the change date and `version` in sync with `plugin.json`. Every `flows[].steps[].from`/`to` must reference a real `layers[].components[].id`, and every component `files[]` path must exist on disk.
- Re-render the viewer: `~/.claude/skills-archive/architecture-page/scripts/render-html.sh --json docs/architecture/architecture.json --output docs/architecture/architecture.html`
- Validate before committing: `~/.claude/skills-archive/architecture-page/scripts/smoke-test.sh --json docs/architecture/architecture.json` — both `[main]` and `[sparse]` must pass.
- For a large or structural change, regenerate from scratch via the `architecture-page` skill rather than hand-editing.
- Ground every claim in live source (run `wc -l`, read the actual file) — never copy a number or path from prose/docs that may be stale.

`docs/.nojekyll` keeps GitHub Pages serving these files verbatim; do not remove it.

## Conventions

- **Commits:** Use conventional commit format — `feat(obsidian-brain):`, `fix:`, `chore:`, `docs:`
- **Python:** stdlib only, no pip dependencies. Test-only exception: CI's pytest jobs `pip install` pytest, pytest-cov, pytest-xdist and PyYAML (`tests/test_ci_workflow.py` reads `ci.yml` with PyYAML, #505). Never import them from `hooks/` or `scripts/`. All hooks must be deterministic and safe to run at session boundaries.
- **Atomic writes:** All vault writes must use temp file + rename pattern (see `write_vault_note()` in `obsidian_utils.py`).
- **Version:** Bump `plugin.json` and `.claude-plugin/marketplace.json` in lockstep (use `scripts/bump-version.sh`), and update `CHANGELOG.md` for releases.
- **Branching:** Never commit directly to develop/main — use feature branches.

## Security Patterns

When writing new hooks, skills, or scripts, follow these rules:

- **Path containment:** Never construct file paths from user input without `resolve()` + `is_relative_to()` containment check against the vault root.
- **No predictable /tmp paths:** Use `~/.claude/obsidian-brain/` (0o700) or `tempfile.mkstemp` — never hardcoded `/tmp/ob-*` paths.
- **No path interpolation in python3 -c:** Always pass paths via `sys.argv`, never as string literals in the source code.
- **JSON via stdin, not shell args:** Use `printf '%s' "$VAR" | python3 -c '... json.load(sys.stdin)'` — never pass JSON arrays as shell arguments.
- **Atomic writes only:** All vault file writes must use temp file + rename — never `sed -i` or direct overwrite.
- **Owner-only permissions:** `0o600` for files containing user data (notes, DB, config). `0o700` for working directories.
- **Cap stdin reads:** Hook entry points must use `sys.stdin.read(1_000_000)` — never unbounded `read()`. This applies to `hooks/` and `scripts/`. The five vendored `.claude/hooks/` gates read up to 16 MiB, as upstream ships them.
- **Scrub secrets:** Apply `scrub_secrets()` to any user message content before writing to vault notes.

## Git Flow Rules

- Never commit directly to `main` or `develop` — use feature branches
- Branch naming: `feature/*`, `release/*`, `hotfix/*`
- Features branch from and merge to `develop`
- Releases branch from `develop`, merge to both `main` and `develop`
- Hotfixes branch from `main`, merge to both `main` and `develop`
- Run `./scripts/commit-preflight.sh` before every commit
- Stage first, then commit in a separate Bash call. The preflight token binds the staged tree, so the hooks refuse a commit that could stage files in the same call (`git add … && git commit …`, `git commit -a`, `-m "$(…)"`).
- The five `.claude/hooks/*.py` gates and `scripts/commit-preflight.sh` are vendored unchanged from harden-repo (v1.5.0, release commit `9424640`, #532). The preflight's repo parts live only in its `__HARDEN_LINT__` (manifest version sync) and `__HARDEN_TEST__` (pytest, 90% gate) marker blocks; anything outside them makes the doctor refuse to update `require-preflight.py`. Fix them upstream, never by hand, and update them with harden-repo's `doctor.py --fix --safe` (or fleet-sync). `tests/test_vendored_hooks.py::test_vendored_files_are_one_released_generation` checks all six against harden-repo's template ledger; it skips with no harden-repo tree (CI), and `OB_HARDEN_REPO_ROOT` names one. The token is `${XDG_CACHE_HOME:-$HOME/.cache}/claude/preflight/harden-token-<hash>`.

## Distribution & Release

obsidian-brain is distributed as a **standalone marketplace from this repo**
(`abhattacherjee/obsidian-brain`). The repo's `.claude-plugin/marketplace.json`
(`source: "./"`) is authoritative — there is **no longer a sync step to the
claude-code-skills monorepo**.

Release flow (Git Flow):
1. `release/*` branch from `develop`; run `scripts/bump-version.sh <part>` to
   bump `plugin.json` and `.claude-plugin/marketplace.json` in lockstep.
2. Update `CHANGELOG.md`.
3. Merge to `main`, tag `vX.Y.Z`, publish a GitHub Release.
4. Back-merge `main` into `develop`.

Users update via `/plugin marketplace update`. Local dev testing uses
`/dev-test install` (which calls `scripts/test-dev-skill.sh`, now
source-agnostic about the cache directory).
