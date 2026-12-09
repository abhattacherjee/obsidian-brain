---
name: consolidate
description: "Batch-cluster vault notes into named themes. Use when: (1) /consolidate to seed themes from unassigned notes, (2) /consolidate stats, (3) /consolidate split <id>, (4) /consolidate merge <a> <b>, (5) /consolidate --full to wipe and recluster everything."
metadata:
  version: 1.0.0
---

# Consolidate — Batch Theme Clustering

Clusters notes into themes (3+ notes per theme), names them via Haiku, and
populates `themes` / `theme_members`. The default run is a NON-destructive
seeder over unassigned notes; `--full` wipes and reclusters everything.

**Tools needed:** Bash

## Procedure

### Repo root — run first

Run this as a command of its own:

```bash
git rev-parse --show-toplevel
```

If it fails (not a git repo), run `pwd` instead. Keep the printed path; the steps below call it `<REPO_ROOT>`. Paste that literal path wherever a block below names `'<REPO_ROOT>'`, in single quotes (write a `'` inside it as `'\''`). Do not put `git` inside `$(...)`: a worktree-isolated session refuses any command substitution whose text contains `git` (#521).

### Step 1 — Parse arguments

- no args / `--full`  → Step 2 (consolidate)
- `stats`             → Step 3
- `split <id>`        → Step 4; bind `THEME_ID=<id>` from the user's numeric argument
- `merge <a> <b>`     → Step 5; bind `A=<a>` and `B=<b>` from the two numeric arguments

### Step 2 — Consolidate (seed or full)

```bash
cd '<REPO_ROOT>'
python3 -c '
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
from consolidate_cli import run_consolidate; run_consolidate(full=(len(sys.argv) > 1 and sys.argv[1] == "--full"))
' "$@"
```

Report the `UNASSIGNED=` (or `SCANNED=` for `--full`), `PRUNED_PROVISIONAL=`,
`CREATED=`, and `THEMES_TOTAL=` lines. If `CREATED=0`, tell the user no clusters of 3+ similar
notes were found (themes need at least 3 notes above the similarity threshold).
Provisional auto notes never join a theme. `PRUNED_PROVISIONAL=<n>` is how many
were removed from existing themes on this run. It is 0 when no themed note
is provisional; a themed note that `capture_select` demotes later is removed on the next run.

### Step 3 — Stats

```bash
cd '<REPO_ROOT>'
python3 -c '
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
from consolidate_cli import run_stats; run_stats()
'
```

Present `THEMES=`, `MEMBERS=`, `UNASSIGNED=` (notes `/consolidate` can place), `PROVISIONAL_UNASSIGNED=` (provisional notes it skips until they are promoted), the `LARGEST` rows, and any `NUDGE`. Include any size warnings with the split suggestion or refusal reason printed below them.

### Step 4 — Split

```bash
cd '<REPO_ROOT>'
python3 -c '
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
from consolidate_cli import run_split; run_split(int(sys.argv[1]))
' "$THEME_ID"
```

Report the `SPLIT` or `NO_SPLIT` line, including the kept and orphaned counts when shown. A `NO_SPLIT` line gives a reason, either `no_subclusters` or `would_orphan` when the split would leave more than half the members without a theme.

### Step 5 — Merge

```bash
cd '<REPO_ROOT>'
python3 -c '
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
from consolidate_cli import run_merge; run_merge(int(sys.argv[1]), int(sys.argv[2]))
' "$A" "$B"
```

Report `MERGED` or the error.
