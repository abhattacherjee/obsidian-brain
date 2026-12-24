"""Pin /recall's Timeline presentation and build instructions (#547, #548)."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import timeline

SKILL = (Path(__file__).resolve().parents[1] / "skills/recall/SKILL.md").read_text(
    encoding="utf-8"
)
STEP3 = SKILL.split("\n### Step 3 ", 1)[1].split("\n### Step", 1)[0]
EDGE_CASES = SKILL.split("\n## Edge Cases\n", 1)[1].split("\n## ", 1)[0]
FRONTMATTER = SKILL.split("---", 2)[1]


def test_step3_names_both_headings():
    assert "### Timeline" in STEP3
    assert "### Recent Session History" in STEP3


TIMELINE_BULLET = (
    '- If the brief contains `### Timeline`, print that section verbatim, including snapshot rows. Do not paraphrase or change the order.'
)
TABLE_BULLET = (
    "- If the brief contains `### Recent Session History` instead, paraphrase each session's Title column into a concise one-line summary (under ~80 characters) that captures the key accomplishment. Keep all other columns (date, duration, branch) verbatim. A Date cell like `2026-09-07 (spans 2026-09-07 to 2026-09-10)` marks a multi-day session whose summary covers the whole span (#358): keep the span text, and do not describe that row's work as done only on its start date."
)
SNAPSHOT_SENTENCE = (
    'Display the `snapshot:` lines from LOAD_MANIFEST as bullet points under the most-recent session in the "Loaded into this conversation" output.'
)
FEWER_THAN_SIX_BULLET = '- **Fewer than 6 sessions:** the history table is shown, not the timeline.'


def test_step3_timeline_bullet_exact():
    assert TIMELINE_BULLET in STEP3.splitlines()


def test_step3_table_bullet_exact():
    assert TABLE_BULLET in STEP3.splitlines()


def test_step3_snapshot_sentence_exact():
    assert SNAPSHOT_SENTENCE in STEP3.splitlines()


def test_edge_case_fewer_than_six_sessions():
    assert FEWER_THAN_SIX_BULLET in EDGE_CASES.splitlines()


def test_description_mentions_timeline():
    (description,) = [
        l for l in FRONTMATTER.splitlines() if l.startswith("description:")
    ]
    assert "Timeline" in description


def test_version_bumped():
    assert re.search(r"^metadata:\n  version: 1\.8\.0$", FRONTMATTER, re.MULTILINE)


# --- Step 2c (#548) ---------------------------------------------------------

STEP2 = SKILL.split("\n### Step 2 ", 1)[1].split("\n### Step", 1)[0]
STEP2C = SKILL.split("\n### Step 2c ", 1)[1].split("\n### Step", 1)[0]
SNIPPET = re.compile(r"^python3 -c '(.*?)' \"\$PROJECT\"$", re.DOTALL | re.MULTILINE)


def test_step2c_is_reached_from_both_paths():
    path_a = STEP2.split("#### Path A", 1)[1].split("#### Path B", 1)[0]
    assert (
        "Update task #2 subject to `No unsummarized notes found` and set to `completed`. Skip to Step 2c."
        in path_a.splitlines()
    )
    assert "Skip to Step 3" not in SKILL
    # Path B ends with its Completion block, and the next heading is Step 2c.
    headings = re.findall(r"^#{3,5} (.+)$", SKILL, re.MULTILINE)
    at = headings.index("Step 2c — Timeline rollups")
    assert headings[at - 1] == "Completion"
    assert headings[at + 1].startswith("Step 3 ")
    assert STEP2C.splitlines()[2].startswith("Run this step after Path A and after Path B.")


@pytest.mark.parametrize("line", [
    "| Non-zero exit | `Step 2c: timeline rollups failed (<last line of stderr>)` |",
    "| `skipped_reason` is `batch_wait` | `Step 2c: P rollup(s) waiting for a batch`, where P is `pending` |",
    "| any other `skipped_reason` | `Step 2c: skipped (<skipped_reason>)` |",
    "| `needed` is 0 | `Step 2c: no rollups needed` |",
    "| `failed` is not 0 or `deferred` is not empty | `Step 2c: timeline rollups: built B of N in C call(s), F failed, D deferred (<reasons>)`, where B, N, C and F are `built`, `needed`, `calls` and `failed`, D is the sum of `deferred` and `<reasons>` lists the keys of `reasons` and `deferred` |",
    "| otherwise | `Step 2c: timeline rollups: built B of N in C call(s)`, from `built`, `needed` and `calls` |",
])
def test_step2c_status_lines(line):
    assert STEP2C.splitlines().count(line) == 1


def test_step2c_failure_row_comes_just_before_otherwise():
    rows = [line.split("|")[1].strip() for line in STEP2C.splitlines() if line.startswith("| ")]
    assert rows[-2:] == ["`failed` is not 0 or `deferred` is not empty", "otherwise"]


def test_step2c_timeout_outlasts_a_build():
    timeout_ms = int(re.search(r"with a timeout of (\d+) ms", STEP2C)[1])
    assert timeout_ms > (timeline.BUILD_DEADLINE + timeline.CALL_TIMEOUT) * 1000


def test_step2c_never_blocks_recall():
    assert "Then go to Step 3 whatever the result. Do not retry," in STEP2C
    assert "with a timeout of 300000 ms" in STEP2C


@pytest.mark.parametrize(("config", "code", "reason"), [
    ({}, 0, "disabled"),
    ({"timeline_enabled": True, "summary_pipeline": "subagent"}, 0, "subagent_pipeline"),
    ({"timeline_enabled": True, "vault_path": "/nonexistent"}, 1, None),
])
def test_step2c_snippet_runs(tmp_path, config, code, reason):
    (snippet,) = SNIPPET.findall(STEP2C)
    claude = tmp_path / ".claude"
    claude.mkdir()
    (claude / "obsidian-brain-config.json").write_text(json.dumps(config), encoding="utf-8")
    env = dict(os.environ, HOME=str(tmp_path), OBSIDIAN_BRAIN_DB=str(tmp_path / "index.db"))
    env.pop("OBSIDIAN_BRAIN_WORKER", None)
    done = subprocess.run(
        [sys.executable, "-c", snippet, "-odd-name"], cwd=Path(__file__).resolve().parents[1],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == code, done.stderr
    if code:
        assert done.stderr.strip().splitlines()[-1].startswith("Timeline build failed: ")
    else:
        result = json.loads(done.stdout)
        assert (result["project"], result["skipped_reason"]) == ("-odd-name", reason)
