# Obsidian Brain

A Claude Code plugin that turns your Obsidian vault into a persistent brain across sessions. Auto-logs sessions, captures curated knowledge, enables project-scoped context resume, and provides fast search across all historical context.

## Why

Claude Code sessions are ephemeral — when you close a session, the context is gone. Your existing CLAUDE.md and memory system help, but they lack:

- **Structured search** across hundreds of past sessions
- **Cross-project pattern discovery** (what approaches have I used before?)
- **Curated knowledge capture** (decisions, error fixes, insights)
- **Visual dashboards** of your coding history

Obsidian Brain bridges this gap by writing structured markdown notes to your Obsidian vault, where Dataview turns them into a queryable knowledge base.

## How It Works

```
CC Session Lifecycle
    |
    |-- SessionStart --> Injects last-session context hint
    |-- PreCompact ---> Saves context snapshot before compression
    |-- every 10 min -> Auto-captures insights, decisions, error-fixes (background)
    |-- /compress ----> You curate & save specific insights
    |-- /recall ------> Loads project context from vault
    |-- /vault-search > Searches across all sessions & insights
    |-- /standup -----> Generates daily/weekly project summaries
    |-- /standup deep > Evidence-based open-item consolidation
    |-- /emerge ------> Cross-project pattern discovery
    |-- /link --------> Cross-references notes with wikilinks
    |-- /retro -------> Session retrospective & process improvements
    |-- /vault-ask ---> Synthesized answers from vault knowledge
    +-- SessionEnd ---> Auto-logs session to vault
```

All data flows are **one-directional filesystem writes** — no MCP server, no REST API, no Obsidian plugins required (except Dataview for dashboards). A local SQLite + FTS5 index enables fast full-text search as the vault scales. Works even when Obsidian isn't running.

## Installation

### Install

```
/plugin marketplace add abhattacherjee/obsidian-brain
/plugin install obsidian-brain@obsidian-brain-repo
```

Then run `/obsidian-setup` once to point the plugin at your Obsidian vault.

#### Migrating from the claude-code-skills version

If you previously installed obsidian-brain from the `claude-code-skills`
marketplace, switching is seamless — your config and vault are untouched, so
**no `/obsidian-setup` is needed**:

1. `/plugin marketplace add abhattacherjee/obsidian-brain`
2. `/plugin install obsidian-brain@obsidian-brain-repo`
3. **Disable or uninstall the old copy** — `/plugin uninstall obsidian-brain@claude-code-skills` — so only one version is enabled.

> **Run only one version at a time.** Keeping both the monorepo and standalone
> plugins enabled simultaneously double-registers the session hooks. A built-in
> guard reduces duplicate notes if both are ever briefly active — it errs toward
> suppressing a duplicate rather than writing two — but the supported
> configuration is a single enabled version.

### Prerequisites

- **Obsidian** with the [Dataview](https://github.com/blacksmithgu/obsidian-dataview) community plugin installed
- **Claude Code** CLI available on PATH
- **Python 3.9 or newer** as `python3` on PATH (the macOS system `python3` is 3.9 and works). Hooks and skills need only the standard library (numpy/scipy are optional speed-ups for clustering).
- Dataview settings: enable **JavaScript Queries** and **Inline Queries**

## Setup

Run `/obsidian-setup` after installation. It will:

1. Ask for your Obsidian vault path
2. Create folders: `claude-sessions/`, `claude-insights/`, `claude-dashboards/`, `claude-check-items/`
3. Copy Dataview dashboard templates into your vault
4. Write machine-local config to `~/.claude/obsidian-brain-config.json`
5. Verify write access with a test file

## Skills

### Core Skills

| Skill | Purpose |
|-------|---------|
| `/obsidian-setup` | First-run vault configuration |
| `/compress` | Curate & save insights from the current session |
| `/recall` | Load project-scoped context from vault history |
| `/vault-search` | Search across all sessions & insights by keyword, tag, or metadata |
| `/decide` | Log architectural decisions (ADR-lite format) |
| `/error-log` | Capture error + root cause + fix for future reference |
| `/vault-import` | Backfill historical sessions (requires `/context:search` and `/context:shield`) |
| `/standup` | Generate daily/weekly summary across projects |
| `/standup deep` | Evidence-based open-item consolidation — dedup, classify (COMPLETED/REDUNDANT/STALE/ACTIVE) using git log, GitHub releases, changelogs, and FTS5 search |
| `/emerge` | Cross-project pattern discovery — scans vault notes within a time window and surfaces technical patterns, process patterns, knowledge gaps, and unnamed habits |
| `/link` | Cross-reference related notes with bidirectional wikilinks |
| `/retro` | Session retrospective — what worked, what didn't, process improvements. `/retro --ship` (from `/ship-issue`) saves and files without asking while the save prompt is almost always a plain "save" |
| `/lessons` | Act on retro lessons that keep coming back: file an issue, raise an issue's milestone or priority, skip or snooze, and confirm rule and memory matches in one batch |
| `/vault-ask` | Ask questions and get synthesized answers grounded in vault history |
| `/check-items` | Cross-project sweep for completed open items — auto-checks off matches after user confirmation |
| `/memory-consolidate` | Move facts out of a project's Claude Code memory into the vault, one note per fact, so `MEMORY.md` shrinks or loses its orphans. Dry run first; originals are backed up, never deleted. |
| `/vault-doctor` | Audit and repair the vault — detects stale `source_session` backlinks and other health issues (dry-run by default) |
| `/vault-reindex` | Refresh the SQLite + FTS5 index after bulk vault edits and keep Timeline rollups for projects with indexed sessions. Use `--full` to rebuild a corrupt index from scratch and clear the cache. |
| `/vault-stats` | Vault health diagnostics and usage analytics — signal coverage, access patterns, importance distribution, top accessed notes. Saves report to vault for trend tracking. |

### Usage Examples

```bash
# Save a specific insight from the current session
/compress the JWT refresh approach we settled on

# Load context when starting work on a project
/recall

# Search across all projects
/vault-search jwt refresh
/vault-search #claude/topic/auth
/vault-search project:api-service type:decision

# Log a decision you just made
/decide chose Redis over Memcached for session store

# Capture an error you just solved
/error-log the CORS issue with Safari

# Import last 30 days of sessions into vault
/vault-import 30d

# Generate today's standup
/standup

# Weekly summary
/standup this week

# Deep analysis — consolidate open items with evidence
/standup deep this week

# Discover patterns across all projects (last 30 days)
/emerge

# Discover patterns for a specific window
/emerge 7d
/emerge 90d

# Auto-suggest note connections
/link

# Link specific notes
/link this session to the redis decision

# Session retrospective
/retro

# Ask a question across all vault history
/vault-ask what patterns have I used for error handling?

# Sweep open items across all projects (default 14-day evidence window)
/check-items

# Sweep with a 30-day evidence window
/check-items 30d
```

## Auto-Logging

Sessions are automatically logged to your vault on every session end (via hooks). No manual action needed. The hook:

1. Reads the session transcript
2. Extracts metadata, user/assistant messages, and tool usage
3. Writes a raw session note immediately (guaranteed, fast)
4. Unsummarized notes are upgraded with AI summaries when `/recall` is invoked

**Smart filtering:** Sessions with fewer than 3 user messages or shorter than 2 minutes are skipped.

## Auto-Capture

While you work, obsidian-brain saves insights, decisions and error-fixes on its own, so you do not have to remember to run `/compress`, `/decide` or `/error-log`. It runs in the background and never adds a turn or a prompt to your session.

- **When:** at most every 10 minutes while the transcript grows, right after an autocompact, when the session ends, and at the next interactive session start for any session that ended with unread transcript (crashed sessions included).
- **Which sessions:** those with 3 or more user messages, plus every session of a project in `auto_capture_headless_projects` (default `["openclaw"]`). One-shot `claude -p` runs that other tools make (graders, routers) are skipped.
- **How:** a detached `claude -p --model sonnet` with every built-in tool off (`--tools ""`) reads the new part of the transcript and returns candidate notes. Its prompt lists the titles this session already captured (up to 40 titles and 6000 bytes), so it does not restate facts it has already saved; for anything not in that list the bar stays low. The same dedup `/compress` uses decides whether each one updates an existing note (an `## Update (<date>) — auto-capture <id>` section) or becomes a new one.
- **Updates stay on topic:** a candidate never updates a note its own session created (auto-captured, or written by hand with that session in `source_session`), and it updates any other note only when its cosine against that note's original text (the note without its auto-capture updates) is at least `auto_capture_update_min_cosine` (default `0.35`). Otherwise it becomes a new note, so a note cannot grow into a catch-all.
- **Split old catch-alls:** `python3 hooks/capture_cli.py split-updates` lists the auto-capture updates that break those two rules, one line per note, and changes nothing. Add `--apply` to move each one to its own new note (same capture id, so Reject still works); every touched note is backed up first to `~/.claude/obsidian-brain/capture/split-backup-<UTC time>/`. After a clean run, running it again right away changes nothing; scores use the live index's term weights, so an update close to the threshold can move on a later run. If a move fails, its section stays in the source note while the moves that worked are removed from it, and the next `--apply` finishes the rest. The dry run needs an existing index (run `/vault-reindex` first) and writes nothing. `--json` prints the report as JSON. Exit 1 means a note, move or repair failed, or the index is unreadable (each is named on stderr; run it again); 2 means nothing could run (no vault, or a dry run without an index).
- **The bar is low on purpose.** A weak note is cheap to reject; a missed one is gone.
- **Where to look:** run `/captures` for the Captures pane (terminal and Claude Desktop). In the terminal, ↑↓ selects a row, `r` rejects it and `s` switches between this session, today and all projects; the selected row's path opens the note in Obsidian. Every captured note has the `claude/auto` tag and `source: auto-capture` in its frontmatter.
- **Reject:** the pane's Reject button moves a new note to `<insights folder>/_rejected/`, or cuts an update section out and saves it there. Nothing is deleted, and the index skips `_rejected/`. Reviewing is optional. The worker reads your recent rejections and stops capturing notes like them.
- **Turn it off:** set `"auto_capture_enabled": false` in the config. Change the batch interval with `auto_capture_interval_minutes`.
- **Cost:** each batch is one Sonnet call on your Claude login. With a subscription that has extra usage turned on, batches can use it.

## Retro Lessons

Every `/retro` ends with `## Process Improvements` items. The same lesson often comes back in many retros. `hooks/retro_rollup.py` groups those items into lessons, so the lesson that causes friction most often rises to the top.

- **Grouping:** for each open item, TF-IDF picks its 10 closest items from other retros, and Claude Haiku says which of them state the same lesson. Verdicts are cached in SQLite (`~/.claude/obsidian-brain/lessons-verdicts.db`), so an item is judged once. A lesson is a star: one centre item plus the items Haiku matched to it, spanning at least two retros.
- **Tracking:** a lesson inherits the issue, memory entry or rule its members were traced to by `/retro`. `refresh-tracking` re-reads each issue's state, milestone and priority label with `gh`.
- **Matching:** `python3 hooks/retro_rollup.py match [--all] [--concurrency N]` looks for an issue, memory entry or rule that already covers a lesson with no trace and no filed issue. It reads open and closed issues with one `gh issue list` per project repo, the memory files, `~/.claude/CLAUDE.md`, the `CLAUDE.md` of the lesson's projects and `SKILL.md` files. TF-IDF picks the one closest document across the three; one Haiku call accepts or rejects it. An accepted match counts as tracking (`tracking_source: match`; the report table adds `(match)`), so the lesson leaves the file-an-issue bucket. A match stays with the lesson and is checked again only when its closest document changes. If an issue listing fails, memory cannot be scanned, a rule file or directory cannot be read, a `project_repos` value is not an `owner/name` repo or Haiku gives no answer, the lesson stays unchecked (never recorded as "no match") and the command exits 1. `refresh-tracking` runs the same check first. `match` never writes to GitHub and never writes a trace: a match reaches the retro notes only when you accept it in `backfill --apply --accept FILE`, and until then the untraced items show the reason `lesson-matched`. On a copy of the vault (551 lessons, 542 with no tracking) it matched 347 and rejected 195, and the file-an-issue bucket went from 542 to 195. The first run made 542 Haiku calls and took 152 s; a rerun took 4 s and made none.
- **Buckets:** raise priority (an open issue, and the lesson still comes back), file an issue (nothing tracks it), fix didn't hold (closed issue, then it came back), rule not followed, tracked and quiet. A lesson with no session in the last 90 days is dormant.
- **Notes:** one note per lesson in `claude-insights/lessons/`, rewritten only when it changes. The Retro Lessons dashboard reads them. The vault index skips them, so `/vault-ask` and `/recall` never cite them. Run `retro_rollup.py snooze <lesson id> <YYYY-MM-DD|none>` (or add `snoozed_until: YYYY-MM-DD` to a note) to hide a lesson until then; a snooze that ends today still hides it.
- **Commands:** `python3 hooks/retro_rollup.py update` (judge new items, regroup, write notes), `rebuild` (regroup from the cache; no verdict calls, only a Haiku name for each new lesson), `refresh-tracking`, `match`, `report [--json]` (each member carries its retro note `date`), `show <lesson id> [--json]` (read-only: the lesson's tracking and each member's wording, scrubbed, with its trace), `snooze <lesson id> <date|none>`, and `backfill [--apply --accept FILE]`. `backfill --accept FILE` without `--apply` is a dry run of that file: it lists the filings and traces the file would cause, calls no `gh` and writes nothing. The dry run lists the traces it would write and, for each lesson with no tracking or gone tracking, the issue it would file (`planned_filings`: lesson, repo, title); it makes no `gh` call. `--apply` acts only on the lessons in the accept file, a JSON list whose entries take one of two forms: `{"lesson_id", "tracking_ref"}` traces the lesson's untraced items to the tracking it already has, and `{"lesson_id", "file_issue": true, "repo"?, "title"?, "body"?, "milestone"?, "labels"?}` runs `gh issue create` for a lesson with no tracking or gone tracking (live tracking is refused), then traces every untraced member to the new issue. The repo is the entry's `repo`, else `project_repos[project]`, else the `origin` remote (github.com only) of `<workspace root>/<project>`, for the project with the most member sessions. Without `body`, the issue body holds the lesson id, counts, project names, dates and `note#item` refs, never item text, and the title is the lesson name. With `body` (which `/lessons` drafts and you confirm), the body is the marker line, your text with secrets scrubbed, then that same facts block. Limits: `title` 1 to 256 characters on one line, `body` up to 20,000, `milestone` 1 to 100, up to 10 `labels` of 1 to 50 characters with no comma; a bad entry, or a `lesson_id` that appears twice, refuses the whole file (exit 2) before any `gh` call. The dry run lists each filing with its repo, title, milestone and labels (`planned_filings`) before you accept. Filing is two-phase: before `gh issue create`, a pending record (repo and a `<!-- retro-lesson:ID -->` marker, which is also the first line of the issue body) is saved to the state file, and if that save fails `gh` is not called. Every `--apply` first reconciles all pending filings, whatever lesson id they sit under: one plain listing of your issues per repo (up to 1,000, so a just-created issue shows up at once), then each record either adopts the issue carrying its marker (with its real state and dates), is cleared because no issue has the marker, or, if the listing fails or comes back full with no match, stays and the run exits 1 with no new issue filed for that lesson. The result lists each one under `reconciled`, and the dry run lists them under `pending_filings` without calling `gh`. A lesson whose merged-in or split-from id already has an issue uses that issue instead of filing another. The issue and its tracking are then saved before any trace is written, so a dry run, the report and a later `update` show the issue even if every trace write fails. Nothing is ticked without an accept.
- **Cost:** the first `update` on a vault with about 3,900 open items makes one Haiku call per item: 3,881 items took 3,611 s (about 60 minutes) at the default concurrency of 8. After that, only new items are judged.
- **`/lessons`:** walks the lessons that need action (raise, then file, then fix didn't hold, then rule not followed; top first; `/lessons 5` limits the count) and asks per lesson: file, raise, skip or snooze. File drafts a title and body from the lesson's items and asks the milestone and priority label; you confirm the draft before anything is sent. Raise shows the tracked issue and only edits its milestone or priority label if you pick that change. Rule and memory matches are confirmed in one batch. At the end it shows a dry run and asks once before `backfill --apply`; `/lessons` never runs `gh issue create` itself.
- **Kept current:** `/retro` starts `retro_rollup.py update --note <the new note>` in the background after its Step 7.5 and prints `lesson update queued`; it never waits or asks. `/standup` has a Recurring lessons section (the top 5, from `report --json`), and in weekly mode (`this week`, `last week`) it refreshes tracking and, when lessons are waiting, asks whether to run `/lessons`. `/emerge` lists lessons that have at least one new item in its window. `lessons_enabled: false` turns off the `/retro` update, the `/standup` offer and `/lessons`.

## Vault Structure

```
YourVault/
  claude-sessions/       # Auto-logged sessions + context snapshots
  claude-insights/       # Curated insights, decisions, error fixes
    lessons/             # Generated retro lesson notes (retro_rollup.py)
  claude-dashboards/     # Dataview query dashboards
  claude-check-items/    # /check-items per-run reports
```

### Folder Details

#### `claude-sessions/` — Session History

Stores auto-logged session notes and context snapshots. Every Claude Code session that meets the minimum threshold (3+ messages, 2+ minutes) gets a note written here automatically on session end.

**What's in each note:** YAML frontmatter (date, project, branch, duration, tags), conversation excerpts (up to 40 turns), tool usage details (commands run, files edited), and either an AI-generated summary or raw data that gets upgraded later.

**How it gets loaded:** When you run `/recall`, the skill reads the **2 most recent sessions** for the current project in detail (most recent in full, second most recent summary + open items only) and lists the **last 5 sessions** as a history table. With `timeline_enabled` set and 6 or more sessions, a **Timeline** of the whole history replaces that table: recent sessions get their own lines, and older ones are grouped into days, weeks, months and quarters to fit `timeline_lines` (default 40). `/recall` writes the day and week lines with a few batched Haiku calls (at most `timeline_max_calls`, default 8). Unsummarized notes are upgraded with AI summaries on the fly during `/recall`.

**Automatic context hint:** The `SessionStart` hook reads the most recent session note and injects a one-line summary at the start of every new conversation, so you always have minimal continuity without running any command.

#### `claude-insights/` — Curated Knowledge

Stores hand-picked insights you save via `/compress`, `/decide`, and `/error-log`. These are the high-signal notes — decisions you made, patterns you discovered, errors you solved.

**What's in each note:** YAML frontmatter (date, project, topic tags, source session), and a structured body that varies by type: insights have summary + details + context; decisions have context + options + rationale + consequences; error fixes have error + root cause + fix + prevention.

**How it gets loaded:** When you run `/recall`, **all insights** for the current project are included in the context brief. Insights are curated and always relevant, so none are filtered out. If the context brief exceeds ~2000 tokens, insight bodies are truncated (titles preserved) after older session summaries are trimmed first.

#### `claude-dashboards/` — Dataview Queries

Contains Obsidian Dataview dashboard templates that auto-update as notes are added. These are for browsing your vault visually in Obsidian — they don't get loaded into Claude Code sessions.

**Dashboards included:** Sessions Overview, Project Index, Weekly Review, Learning Velocity, Decision Timeline, Open Items. See the [Dataview Dashboards](#dataview-dashboards) section below for descriptions.

**Requires:** [Dataview](https://github.com/blacksmithgu/obsidian-dataview) community plugin with JavaScript Queries enabled.

#### `claude-check-items/` — Open Item Reports

Holds per-run reports produced by `/check-items`: a markdown note per scope (project or `all`) per day, listing the open-item groups, AI classifications (DONE / NEEDS-ACTION / REVIEW / STALE / ACTIVE), and the audit trail of any auto-applied checkoffs. `REVIEW` items name a shipped-looking component, branch, or feature that couldn't be confirmed `DONE` — they surface in their own `## Review` section for a human look rather than landing silently in `Active`. These are notes you read, not Dataview queries — they live in their own folder so dashboards stay browseable.

**Configuration:** Folder name is set by `check_items_folder` in `~/.claude/obsidian-brain-config.json` (default `claude-check-items`). To keep the legacy v2.5.0 location, set it to `"claude-dashboards"`. Existing files in `claude-dashboards/check-items-*.md` are not migrated automatically.

### Context Loading Summary

| Trigger | What Gets Loaded | Automatic? |
|---------|-----------------|------------|
| New session starts | One-line hint from last session (SessionStart hook) | Yes |
| `/recall` | 2 recent sessions + all insights for current project (~2000 tokens) | Manual |
| `/recall <project>` | Same as above, scoped to a different project | Manual |
| `/vault-search <query>` | Matching notes across all projects | Manual |
| Context compression | Snapshot saved to vault (PreCompact hook) | Yes |

### Note Types

| Type | Tag | Created By |
|------|-----|------------|
| Session Log | `claude/session` | Auto (SessionEnd hook) |
| Context Snapshot | `claude/snapshot` | Auto (PreCompact hook) |
| Curated Insight | `claude/insight` | `/compress` |
| Decision | `claude/decision` | `/decide` |
| Error Fix | `claude/error-fix` | `/error-log` |
| Imported Session | `claude/imported` | `/vault-import` |
| Standup | `claude/standup` | `/standup` |
| Retrospective | `claude/retro` | `/retro` |
| Retro Lesson | `claude/lesson` | `retro_rollup.py` (generated, not indexed) |

### Tag Convention

All tags use the `claude/` prefix to separate from your existing vault tags:

- `claude/session`, `claude/insight`, `claude/decision`, `claude/error-fix`, `claude/snapshot`, `claude/standup`, `claude/retro`, `claude/lesson`
- `claude/project/<name>` — project scoping
- `claude/topic/<topic>` — domain/technology tags
- `claude/auto` — auto-generated content
- `claude/imported` — backfilled via `/vault-import`

## Dataview Dashboards

Seven dashboard templates are installed to `claude-dashboards/`:

- **Sessions Overview** — recent sessions, insights, and active decisions across all projects
- **Project Index** — sessions grouped by project with counts and date ranges
- **Weekly Review** — this week's activity
- **Learning Velocity** — topic frequency from curated insights, recent retrospectives, and error patterns
- **Decision Timeline** — chronological view of all decisions with active/superseded status tracking
- **Open Items** — cross-project view of all unchecked `- [ ]` items from session notes' Open Questions sections, scoped to the last 90 days
- **Retro Lessons** — lessons that came back across retros, in five tables: raise priority, file an issue, fix didn't hold, rule not followed, tracked and quiet; plus a dormant table. Ranked by sessions in the last 90 days

These use [Dataview](https://github.com/blacksmithgu/obsidian-dataview) queries that auto-update as new notes are added.

## Configuration

Machine-local config at `~/.claude/obsidian-brain-config.json`:

```json
{
  "vault_path": "/path/to/your/vault",
  "sessions_folder": "claude-sessions",
  "insights_folder": "claude-insights",
  "dashboards_folder": "claude-dashboards",
  "check_items_folder": "claude-check-items",
  "wiki_folder": "claude-wiki",
  "min_messages": 3,
  "min_duration_minutes": 2,
  "summary_model": "haiku",
  "auto_log_enabled": true,
  "snapshot_on_compact": true,
  "snapshot_on_clear": true,
  "auto_capture_enabled": true,
  "auto_capture_interval_minutes": 10,
  "auto_capture_headless_projects": ["openclaw"],
  "auto_capture_update_min_cosine": 0.35,
  "lessons_enabled": true,
  "lessons_recent_days": 90,
  "lessons_concurrency": 8,
  "project_repos": {}
}
```

The four `lessons_*`/`project_repos` keys belong to the retro lessons rollup. `lessons_recent_days` sets the ranking window and the dormant cut-off; `lessons_concurrency` caps parallel Haiku calls (1 to 16). `project_repos` (project → `owner/repo`, used by `match` and issue filing) is optional: without it the repo comes from the `origin` remote of `<workspace root>/<project>`. `lessons_enabled` set to `false` turns off the `/retro` background update, the `/standup` offer to run `/lessons`, and `/lessons` itself.

`retro_autosave_metrics` (optional, not in the example above) is the absolute path of the metrics script `/retro --ship` reads to decide whether it may save without asking (#516). The default is `~/.claude/factory/metrics/scripts/factory-metrics.py`. Without that script, `/retro --ship` always asks.

The factory digest keys are optional and not in the example above (#515). `factory_home` is the directory that holds `.claude/factory` (default `~`). `factory_metrics` is the absolute path of the script that prints `lanes --json` (default `~/.claude/factory/metrics/scripts/factory-metrics.py`). `factory_spend_cmd` is the command, as a list of strings, that prints spend with `--days 1 --json`; without it the spend line reads `unknown`. `factory_spend_baseline` is the spend baseline in US dollars a day; without it the spend line has no comparison. On a machine with no `~/.claude/factory`, `/standup` has no factory section. `scripts/install-factory-digest.sh` installs the twice-daily timer (07:10 and 18:10) that writes the digest note; run it from the main checkout, not a worktree.

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `CHECK_ITEMS_PREFILTER` | `on` | Set to `off` to disable the L2 evidence-presence pre-filter and route all L1-miss items to the `claude -p` sub-agent. Useful for debugging or A/B comparison. L1 cache is unaffected. |
| `OBSIDIAN_BRAIN_CAPTURE_DISABLED` | unset | Set to `1` to stop auto-capture from starting workers. The test suite sets it. |
| `CHECK_ITEMS_SUBAGENT_TIMEOUT_SEC` | `180` | Timeout in seconds for each `claude -p` sub-agent call during `/check-items` Stage 4 classification. |

## Multi-Device Support

- **Obsidian Sync:** Works seamlessly — all vault writes are new markdown files (no conflict risk). Config lives at `~/.claude/` (machine-local, outside the vault).
- **Exclude `claude-insights/_provisional/` from Obsidian Sync** (Settings → Sync → Excluded folders). Auto-capture keeps the notes it did not promote there; `/vault-ask` and `/recall` skip them anyway, and leaving them out keeps thousands of files off your other devices. Run `python3 scripts/capture_provisional_relocate.py` (a dry run) and then `--apply` once to move notes captured before #465.
- **New machine setup:** Install the plugin, run `/obsidian-setup` with your vault path on that machine.

## Troubleshooting

### Setup fails silently / writes not working

**Symptom:** `/obsidian-setup` appears to complete but config file, vault folders, or dashboards were not created.

**Cause:** Claude Code's permission mode or filesystem sandbox is blocking writes outside the working directory.

**Fix:** Press `Shift+Tab` and switch to "accept edits" mode, then re-run `/obsidian-setup`. For a permanent fix, use `/config` to change `permissions.defaultMode`, or add paths to `sandbox.filesystem.allowWrite` in `~/.claude/settings.json`. **Use absolute paths** — `~` is not expanded inside JSON string values:

```json
{
  "sandbox": {
    "filesystem": {
      "allowWrite": ["/Users/you/.claude", "/Users/you/Documents/vault-parent"]
    }
  }
}
```

Replace `/Users/you` with your actual home directory (run `echo $HOME` to find it).

### `python` not found on macOS

**Symptom:** Hook scripts fail with "command not found: python".

**Cause:** macOS ships `python3`, not `python`.

**Fix:** The hooks use `python3` by default. If you see this error, check that `python3` is on your PATH (`which python3`). Install via Xcode Command Line Tools (`xcode-select --install`) or Homebrew (`brew install python`).

### `TypeError: unsupported operand type(s) for |` on every turn

**Symptom:** A "Stop hook error" after every response, or `/recall` failing, with `TypeError: unsupported operand type(s) for |: 'type' and 'NoneType'` from `obsidian_utils.py`.

**Cause:** v3.6.0 used Python 3.10+ syntax, and your `python3` is 3.9 ([#371](https://github.com/abhattacherjee/obsidian-brain/issues/371)).

**Fix:** Update the plugin (`/plugin marketplace update`). The release after 3.6.0 works on Python 3.9 again. Until you can update, put a Python 3.10 or newer first on your PATH as `python3` (for example Homebrew's `python3`), or stay on v3.5.0, which runs on 3.9.

### Vault path not writable

**Symptom:** Setup reports the vault path is not writable, or session notes fail to save.

**Cause:** Directory permissions, Obsidian Sync lock files, or cloud sync conflicts.

**Fix:** Check `ls -la` on the vault directory. Ensure your user owns it and has write permission. If using Obsidian Sync or iCloud, ensure the sync agent isn't locking files during writes.

## Architecture

📐 **[Interactive architecture page](https://abhattacherjee.github.io/obsidian-brain/architecture/architecture.html)** — explore the layers, named data flows (as sequence diagrams), key types, and design tradeoffs in your browser (served via GitHub Pages).

- **Integration pattern:** Direct filesystem writes (no MCP, no REST API, no Obsidian plugins needed)
- **Hook scripts:** Pure Python (stdlib only), deterministic behavior
- **Summarization:** Best-effort at SessionEnd, deferred to `/recall` for reliable upgrade
- **Vault index:** SQLite + FTS5 full-text search database (`~/.claude/obsidian-brain-vault.db`) for fast search and context-driven insight ranking. Lazy mtime sync keeps the index current without rebuilding on every access. Powers `/vault-search`, `/vault-ask`, and smart insight ranking in `/recall`.
- **Complements** existing CC memory system — runs alongside, not replacing

## License

MIT
