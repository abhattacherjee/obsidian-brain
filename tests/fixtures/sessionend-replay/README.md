# SessionEnd replay fixtures

This corpus is entirely synthetic. [generate.py](generate.py) builds each transcript
from fixed IDs, UTC timestamps, and filler messages. Regenerate all six files from
the repository root with `python3 tests/fixtures/sessionend-replay/generate.py`.
Pass `--out DIR` to write a copy elsewhere.

The table gives the expected results from `scripts/dev-test/replay-sessionend.py`
with `min_messages` set to 3 and `min_duration_minutes` set to 2. Pass the fixture
as `--jsonl` and its recorded directory as `--cwd`. The first four use
`/workspace/obsidian-brain`. The two worktrees append `--issue-a` and `--issue-b`
to that path. Run with an isolated `HOME` and vault. The CLI stages each fixture
at `.claude/projects/<cwd-slug>/replay-<fixture-stem>.jsonl` under that home
and passes the fixture stem to SessionEnd as its session ID.

For every manual SessionEnd replay, with or without `--dry-run`, set `OBSIDIAN_BRAIN_CAPTURE_DISABLED=1`. `--dry-run` still runs the SessionEnd hook, whose `finally` block calls `_launch_capture`. For example `OBSIDIAN_BRAIN_CAPTURE_DISABLED=1 HOME="$ISOLATED_HOME" python3 scripts/dev-test/replay-sessionend.py --jsonl <fixture> --cwd <cwd> --json`. Without it, the replay can reach `_launch_capture` and start a detached `claude -p`; the pytest suite sets it in `tests/conftest.py`.

| Fixture | What it exercises | SessionEnd (`--json`) | `msgs` | Vault writes | Reaper (`--mode reaper --dry-run --json`) | Reaped |
| --- | --- | --- | --- | ---: | --- | ---: |
| `long-session-above-threshold.jsonl` | Three prompts over 1,841 minutes across New Year | `OK_RAW_NOTE_ONLY` | `"3"` | 1 | `REAPED_OK` | 1 |
| `long-session-truncated.jsonl` | Same duration, one prompt survives truncation | `SKIPPED_BELOW_THRESHOLD` | `"1"` | 0 | `SKIPPED_BELOW_THRESHOLD` | 0 |
| `short-session-14msg-truncated.jsonl` | One of 14 prompts survives in a three-minute transcript | `SKIPPED_BELOW_THRESHOLD` | `"1"` | 0 | `SKIPPED_BELOW_THRESHOLD` | 0 |
| `short-session-5msg-truncated.jsonl` | All five prompts are omitted from a two-minute transcript | `SKIPPED_BELOW_THRESHOLD` | `"0"` | 0 | `SKIPPED_BELOW_THRESHOLD` | 0 |
| `worktree-deleted-a.jsonl` | Two prompts recorded in the absent issue-a checkout | `SKIPPED_BELOW_THRESHOLD` | `"2"` | 0 | `SKIPPED_BELOW_THRESHOLD` | 0 |
| `worktree-deleted-b.jsonl` | Two prompts recorded in the absent issue-b checkout | `SKIPPED_BELOW_THRESHOLD` | `"2"` | 0 | `SKIPPED_BELOW_THRESHOLD` | 0 |

The three truncated files retain the head and tail of a generated transcript.
The intervening `truncated` record gives its original byte and record counts.
Each tail retains a user-role tool result, which contributes zero user texts.
