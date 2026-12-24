"""Pin /recall's Timeline presentation instructions (#547)."""

import re
from pathlib import Path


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
