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


def _step3_line(heading):
    (line,) = [l for l in STEP3.splitlines() if l.startswith("- ") and heading in l]
    return line


def test_step3_timeline_is_verbatim():
    line = _step3_line("`### Timeline`")
    lowered = line.lower()
    assert "print that section verbatim" in lowered
    assert "not print" not in lowered
    assert "never print" not in lowered
    before = lowered.split("print that section verbatim", 1)[0].split()[-3:]
    assert not {"not", "never"} & set(before)


def test_step3_table_is_paraphrased():
    line = _step3_line("`### Recent Session History`").lower()
    assert "paraphrase each session's title column" in line
    assert "do not paraphrase" not in line


def test_edge_case_fewer_than_six_sessions():
    assert re.search(
        r"Fewer than 6 sessions:\**.*history table is shown", EDGE_CASES
    )


def test_description_mentions_timeline():
    (description,) = [
        l for l in FRONTMATTER.splitlines() if l.startswith("description:")
    ]
    assert "Timeline" in description


def test_version_bumped():
    assert re.search(r"^metadata:\n  version: 1\.8\.0$", FRONTMATTER, re.MULTILINE)
