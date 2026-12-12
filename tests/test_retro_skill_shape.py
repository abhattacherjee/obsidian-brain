# Frozen from skills/retro/SKILL.md at origin/develop 44056fb (48,976 chars) for #561. Do not regenerate these lists from the edited file.
import re
from pathlib import Path

import pytest


SKILL = Path(__file__).resolve().parents[1] / "skills" / "retro" / "SKILL.md"

STEP_HEADINGS = (
    "### Step 1 — Read config",
    "### Step 1b — Decide the save mode (only with `--ship`)",
    "### Step 2 — Validate vault access",
    "### Step 3a — Discover full session evidence",
    "### Step 3 — Analyze the session honestly",
    "### Step 4 — Structure the retrospective",
    "### Steps 5 to 8 run inline",
    "### Step 5 — Derive session ID and backlinks",
    "### Step 6 — Show preview and ask for edits",
    "### Step 7 — Generate filename and write",
    "### Step 7.5 — Classify and file process improvements (DO THIS BEFORE Step 8)",
    "### Step 7.6 — Queue the lesson update",
    "### Step 8 — Confirm",
)

# Exclude fences containing def _ob_hooks and the Step 7 sentence explaining
# the HOOKS= lookup because #561 rewrites the resolver blocks and that one sentence.
STOP_PHRASES = (
    "Do not skip steps or reorder them.",
    "Do not put `git` inside `$(...)` on a `cd` line",
    "Stop here if config is missing.",
    "Stop here if FAIL.",
    "never interpolated into the Python source itself (repo security rule).",
    "do not append a literal placeholder string.",
    "do not include the `## Evidence Consulted` section in Step 4 in either case.",
    "Do not mine a prior retro's own body for content to fold into this one's findings",
    "do not silently \"consider\" snapshots; print the digest:",
    "do not print a duplicate",
    "never rely on the digest alone.",
    'whenever `bundle["snapshots"]` was non-empty, render BOTH lines even at count 0',
    "an all-excluded session is never indistinguishable from a no-snapshot one.",
    "`SESSION_NOTE` = `bundle[\"_ctx\"][\"resolved_source_session_note\"]` (**not** `session_note_name`",
    "Also omit `source_session_note` whenever `SESSION_NOTE` is empty",
    '`SESSION_NOTE` is empty (`""`), even when `SESSION_ID` is known',
    "do not write `source_session_note: \"\"`",
    "do not print the preview",
    "and do not ask.",
    "If cancel, stop here.",
    "The note text never goes into the Bash command",
    "the steps below call it `<NOTE_PATH>`.",
    "Shell variables do not survive between Bash calls",
    "wherever `<NOTE_PATH>` appears, paste the literal path in its place.",
    "so the note text is not lost, and stop here",
    "do not proceed to arming the classification gate below on a failed write",
    "surface the error and stop — do not loop.",
    "This arms the `obsidian_retro_gate.py` **Stop** hook",
    "`<NOTE_PATH>` is the path from the `OK:` line above.",
    "the gate stays inactive — never blocking the session.",
    "the gate did **NOT** arm",
    "do not let it scroll past silently",
    "Do not print a \"saved\" confirmation that implies the classification step is enforced when it is not.",
    "do not print the \"saved\" confirmation until this step is complete.",
    "it is a Stop-hook gate that blocks the turn from ending until you clear it here",
    "do not manufacture issues from informational insights.",
    "for a one-line confirm; never skip tracking.",
    "The Stop hook then blocks once and clears itself on the re-entry.",
    "Never invent a trace to get past the gate.",
    "The Stop hook will catch it",
    "It never asks,",
    "never waits and",
    "never checks the result:",
    "never block `/retro`.",
    "Replace `<NOTE_PATH>` with the path from Step 7:",
    "replacing `<NOTE_PATH>` with the literal path `note_writer.py` printed after `OK:` in Step 7:",
    "ls -l '<NOTE_PATH>'",
    "Step 7 never printed an `OK:` line",
    "Never print \"saved\" without this check.",
    "> - File: `<NOTE_PATH>` (the path from note_writer's `OK:` line)",
    # Code comments inside Step 3a's resolver fence; #561 keeps them.
    "# Loud, never silent:",
    "Never the token itself in the message",
    "# NOTE: no apostrophes in this block",
)


def test_step_order():
    lines = SKILL.read_text(encoding="utf-8").splitlines()
    assert tuple(line for line in lines if line.startswith("### Step")) == STEP_HEADINGS


def test_no_references_dir():
    assert not (SKILL.parent / "references").exists()


@pytest.mark.parametrize("phrase", STOP_PHRASES)
def test_stop_and_do_not_phrases_kept(phrase):
    assert phrase in SKILL.read_text(encoding="utf-8")


def test_stop_phrases_are_unique_and_present_now():
    assert len(STOP_PHRASES) == len(set(STOP_PHRASES))
    text = SKILL.read_text(encoding="utf-8")
    for phrase in STOP_PHRASES:
        assert phrase in text


def test_no_inline_resolver():
    text = SKILL.read_text(encoding="utf-8")
    assert "def _ob_hooks" not in text
    assert "known_marketplaces.json" not in text


def test_char_cap():
    text = SKILL.read_text(encoding="utf-8")
    # 48,976 chars on develop 44056fb minus the 7,000 #561 requires; counts characters, not bytes
    assert len(text) <= 41_976


def test_helper_bootstrap():
    text = SKILL.read_text(encoding="utf-8")
    assert "ob_hooks_path.py" in text
    assert "runpy.run_path(sys.argv[1])" in text
    # Only shell lines count: Step 1's prose warning itself names `git` and `$(...)`.
    fenced = re.findall(r"^\s*```bash\n(.*?)^\s*```", text, re.MULTILINE | re.DOTALL)
    assert len(fenced) >= 9
    shell_lines = [line for block in fenced for line in block.splitlines()]
    assert all("$(" not in line or "git" not in line for line in shell_lines)


def test_every_hooks_reader_gets_the_step_1_path():
    text = SKILL.read_text(encoding="utf-8")
    fenced = re.findall(r"^\s*```bash\n(.*?)^\s*```", text, re.MULTILINE | re.DOTALL)
    assert all("HOOKS=$(" not in block for block in fenced)

    python_readers = [block for block in fenced if 'os.environ["OB_HOOKS"]' in block]
    assert len(python_readers) == 3
    for block in python_readers:
        assert any(
            line.strip().startswith("OB_HOOKS='<HOOKS>' python3 -c '")
            for line in block.splitlines()
        )

    shell_readers = [block for block in fenced if '"$HOOKS/' in block]
    assert len(shell_readers) == 5
    for block in shell_readers:
        lines = [line.strip() for line in block.splitlines()]
        first_use = next(i for i, line in enumerate(lines) if '"$HOOKS/' in line)
        assert "HOOKS='<HOOKS>'" in lines[:first_use]
