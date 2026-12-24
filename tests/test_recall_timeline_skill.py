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


def test_step3_timeline_is_verbatim():
    assert any(
        "### Timeline" in line and re.search(r"\bverbatim\b", line)
        for line in STEP3.splitlines()
    )


def test_edge_case_fewer_than_six_sessions():
    assert "Fewer than 6 sessions" in EDGE_CASES


def test_version_bumped():
    assert re.search(r"^metadata:\n  version: 1\.8\.0$", FRONTMATTER, re.MULTILINE)
