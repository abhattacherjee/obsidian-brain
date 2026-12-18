---
name: vault-reindex
description: Rebuild the SQLite FTS5 vault index. Non-destructive by default — preserves Friston activation data (access_log, themes, theme_members) and cached Timeline rollups; only regenerates derivable tables. Opt into `--full` for a complete wipe.
metadata:
  version: 2.0.0
---

# Vault Reindex — Rebuild FTS5 Index

Regenerates the `notes` and `notes_fts` tables from on-disk state. Use when the index is stale, corrupt, after bulk edits in Obsidian, or to purge leftover rows from pytest fixtures.

**Tools needed:** Bash

## Modes

- **Default (`/vault-reindex`)** — non-destructive. Reconciles the note index with current vault contents via an mtime-incremental sync: newly added notes get indexed, notes deleted from disk are removed, rows with paths outside the current scanned folders (pytest pollution, stale mounts) are cleaned up. **Preserves** `access_log` (ACT-R activation history), `themes`, and `theme_members` (cluster centroids + surprise scores). It keeps `timeline_rollups` for projects with indexed sessions and prunes rows for projects with no sessions. It also prunes note-based orphan rows. **Does not** re-tokenise unchanged notes or rebuild FTS/term_df for them — if an existing row is internally corrupted but its on-disk mtime hasn't changed, only `--full` will fix it.
- **`/vault-reindex --full`** — destructive. Deletes the entire `~/.claude/obsidian-brain-vault.db` file and rebuilds from an empty schema. The rebuild clears Friston data and cached Timeline rollups. Required when the schema is corrupt/incompatible or when derivable tables need a clean-slate rebuild.

## Procedure

Follow these steps exactly. Do not skip steps or reorder them.

### Step 1 — Parse arguments and load config

If the user passes `--full`, set `FULL_MODE=true`; otherwise `FULL_MODE=false`.

Run:

```bash
python3 -c '
import sys, os, glob
import glob, json, os, re, sys
def _ob_hooks():
    try:
        for _m in json.load(open(os.path.expanduser("~/.claude/plugins/known_marketplaces.json"))).values():
            _s = _m.get("source") if isinstance(_m, dict) else None
            if not (isinstance(_s, dict) and _s.get("source") == "directory"):
                continue
            _i = _m.get("installLocation") if isinstance(_m, dict) else None
            if not (isinstance(_i, str) and os.path.isabs(_i)):
                continue
            _h = os.path.join(_i, "hooks")
            if os.path.isfile(os.path.join(_h, "obsidian_utils.py")):
                return _h
    except Exception:
        pass
    _c = [_d for _d in glob.glob(os.path.expanduser("~/.claude/plugins/cache/*/obsidian-brain/*/hooks")) if re.fullmatch("[0-9]+([.][0-9]+)*", _d.split("/")[-2])]
    return max(_c, key=lambda _p: ([int(_n) for _n in _p.split("/")[-2].split(".")], _p), default="hooks")
sys.path.insert(0, _ob_hooks())
from obsidian_utils import load_config
c = load_config()
if not c.get("vault_path"):
    print("ERROR: vault_path not configured", file=sys.stderr)
    sys.exit(1)
print("VAULT=" + c["vault_path"])
'
```

Parse each output line as KEY=VALUE, splitting on the first `=`.

If config is missing or the command fails, tell the user:

> Config not found. Run `/obsidian-setup` first to configure your vault path.

Stop here if config is missing.

### Step 2 — Confirm full mode (only if `--full`)

If `FULL_MODE=true`, warn the user before proceeding:

> ⚠️ **Full rebuild requested.** This will **delete** `access_log`, `themes`, `theme_members`, and `timeline_rollups` (activation history, cluster centroids, surprise scores and cached Timeline summaries). Activation tables do not regenerate automatically — activation signal accumulates over time as you run `/recall`, `/vault-search`, and `/vault-ask`. Themes rebuild through `/consolidate`. Once Timeline rollup generation is available, each project's next `/recall` can rebuild rollups in up to `timeline_max_calls` model calls.
>
> Continue? Reply `yes` to confirm, anything else to cancel.

Wait for confirmation. Abort if the user does not reply `yes`. If cancelled, tell them they can run the default `/vault-reindex` (without `--full`) for a non-destructive rebuild.

### Step 3 — Rebuild

Run, passing `VAULT_PATH` and `FULL_MODE` as command-line arguments. The folders come from a fresh read of the config, not the session cache. The snippet refuses (exit 1) when that read's `vault_path` does not match `VAULT_PATH` (an unreadable config falls back to defaults) or when `wiki_folder` is invalid:

```bash
python3 -c '
import sys, os, glob, time, json
import glob, json, os, re, sys
def _ob_hooks():
    try:
        for _m in json.load(open(os.path.expanduser("~/.claude/plugins/known_marketplaces.json"))).values():
            _s = _m.get("source") if isinstance(_m, dict) else None
            if not (isinstance(_s, dict) and _s.get("source") == "directory"):
                continue
            _i = _m.get("installLocation") if isinstance(_m, dict) else None
            if not (isinstance(_i, str) and os.path.isabs(_i)):
                continue
            _h = os.path.join(_i, "hooks")
            if os.path.isfile(os.path.join(_h, "obsidian_utils.py")):
                return _h
    except Exception:
        pass
    _c = [_d for _d in glob.glob(os.path.expanduser("~/.claude/plugins/cache/*/obsidian-brain/*/hooks")) if re.fullmatch("[0-9]+([.][0-9]+)*", _d.split("/")[-2])]
    return max(_c, key=lambda _p: ([int(_n) for _n in _p.split("/")[-2].split(".")], _p), default="hooks")
sys.path.insert(0, _ob_hooks())
from obsidian_utils import load_config, indexed_folders
from vault_index import rebuild_index
t0 = time.time()
full = sys.argv[2].lower() == "true"
try:
    cfg = load_config(fresh=True)
    # An unreadable config falls back to defaults (vault_path ""); its
    # default folders would make the rebuild prune every custom folder.
    if cfg.get("vault_path") != sys.argv[1]:
        raise ValueError("config vault_path %r does not match %r (config unreadable or changed)" % (cfg.get("vault_path"), sys.argv[1]))
    folders = indexed_folders(cfg, strict=True)
except ValueError as exc:
    # A rebuild prunes rows outside the scanned folders; refuse rather than
    # silently drop the wiki folder and its rows (#393).
    print(f"ERROR: {exc}. Fix it with /vault-config, then re-run.", file=sys.stderr)
    sys.exit(1)
stats = rebuild_index(sys.argv[1], folders, full=full)
stats["folders"] = [{"name": f, "exists": os.path.isdir(os.path.join(sys.argv[1], f))} for f in folders]
stats["elapsed"] = round(time.time() - t0, 1)
# Derive mode from the returned stats, not the CLI flag — rebuild_index()
# can fall through to a full rebuild internally (missing DB, legacy schema)
# even when the caller asked for preserve mode. Presence of "preserved"
# in the stats dict is the single source of truth.
stats["mode"] = "preserve" if "preserved" in stats else "full"
print(json.dumps(stats))
' "$VAULT_PATH" "$FULL_MODE"
```

If the command fails (non-zero exit or exception in output), tell the user:

> Index rebuild failed. Check that the vault path is accessible and that the plugin is installed. Error: `<stderr>`

Stop here on failure.

### Step 4 — Report

Parse the JSON output from Step 3. Extract:

- `inserted` — total notes indexed
- `skipped` — sum of `unchanged` + `malformed` (kept for backward compatibility; do not report this alone — it conflates a healthy outcome with a real one)
- `unchanged` — notes whose mtime matched the index; nothing to do, the healthy common case
- `malformed` — uncapped count of files whose frontmatter failed to parse or that could not be read (reason `unreadable`, for example a file deleted mid-sync). Previously indexed files keep their last-good content. New files with these errors remain unindexed.
- `malformed_files` — list of `{"file": <sanitized basename>, "reason": <classifier>}`, capped (currently 20 entries) even when `malformed` is larger
- `unreadable_dirs` — folders that could not be listed because of a permission or I/O error. In preserve mode the sync kept their indexed notes; in full mode the index was wiped first, so their notes are not indexed.
- `unreadable_dir_names` — their vault-relative paths, capped at 20 entries.
- `foreign_deleted` — rows dropped because their path is outside every scanned folder (non-destructive mode only)
- `folders` — list of `{"name", "exists"}` for each folder scanned
- `excluded` — notes skipped on purpose because their type is never indexed (the wiki's own `index.md` and `log-*.md` files, typed `claude-wiki-index`, #383); not a problem
- `elapsed` — time in seconds
- `by_type` — dict mapping note type to count
- `mode` — `"preserve"` or `"full"`
- `preserved` — dict with `access_log`, `themes`, `theme_members`, and `timeline_rollups` counts (non-destructive mode only)
- `pruned_orphans` — dict with `access_log`, `themes`, `theme_members`, and `timeline_rollups` pruned counts (non-destructive mode only)
- `access_log_gc` — access rows dropped because a note had more than 1,000 (the newest 1,000 per note are kept, #448); always 0 in full mode

Present this report:

> **Rebuilt vault index** (`<mode>` mode): `<inserted>` notes indexed in `<elapsed>`s
>
> | Type | Count |
> |------|-------|
> | claude-session | `<count>` |
> | claude-insight | `<count>` |
> | ... | ... |
>
> Unchanged: `<unchanged>` file(s) already indexed (nothing to do). Malformed: `<malformed>` file(s) could not be read or had frontmatter that failed to parse.

Add a line naming the scanned folders from `folders`, marking each one whose `exists` is false as "(missing or inaccessible)". A missing `wiki_folder` usually means a typo in the config or that `/obsidian-setup` has not been re-run. If `excluded` is greater than 0, add: "Skipped `<excluded>` wiki index/log file(s) (not knowledge, never indexed)." If `foreign_deleted` is greater than 0, add: "Dropped `<foreign_deleted>` row(s) for notes outside the scanned folders (a folder was renamed or removed from the config, or old test data)." If `access_log_gc` is greater than 0, add: "Trimmed `<access_log_gc>` old access row(s) (kept the newest 1,000 per note)."

If `unreadable_dirs` is greater than 0, add "Could not read `<unreadable_dirs>` folder(s): `<unreadable_dir_names joined>`." Join the names with ", " and append "(first 20 shown)" when the count exceeds the list length. In preserve mode, follow with "Their notes stayed in the index; fix the folder permissions and re-run." In full mode, follow with "Their notes are not in the index until you fix the folder permissions and re-run."

Only include rows in the table for types that appear in `by_type` (omit zero-count types). Sort rows by count descending.

**If `malformed` is greater than 0**, list the named files so the user can act:

> **Malformed files:**
> - `<file>` — `<reason>`
> - ...

List every entry in `malformed_files`. If `malformed` exceeds the length of `malformed_files` (the report is capped), append, using the actual number of entries you just listed rather than a hardcoded number:

> Showing the first `<len(malformed_files)>` of `<malformed>` malformed file(s); re-run after fixing these to surface the rest.

**Additional section — non-destructive mode only:**

> **Index data preserved:**
> - `access_log`: `<access_log>` activation event(s)
> - `themes`: `<themes>` cluster(s)
> - `theme_members`: `<theme_members>` assignment(s)
> - `timeline_rollups`: `<timeline_rollups>` cached rollup(s)
>
> Pruned `<pruned_access_log>` orphaned access-log row(s) and `<pruned_theme_members>` orphaned theme-member row(s) referencing notes no longer in the current index scope (either deleted from disk or outside the scanned folders). Removed `<pruned_themes>` empty theme(s) and `<pruned_timeline_rollups>` rollup(s) for projects with no indexed sessions.

If all four reported pruned counts are 0, replace the pruning line with `No orphan rows to prune.`.

**Additional section — full mode only:**

> ⚠️ **Friston data cleared:** `access_log`, `themes`, and `theme_members` are now empty. Activation signal will rebuild as you use the vault. The full rebuild also cleared `timeline_rollups`.

If `inserted`, `skipped`, and `unreadable_dirs` are all 0, also tell the user:

> No notes found. Verify that the folders listed in `folders` (under `<VAULT>`) exist and contain markdown files.
