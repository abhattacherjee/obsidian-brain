"""#516 - /retro --ship may save and file without asking.

These tests pin what retro SKILL.md must say for the auto path, and run the
Step 1b fallback lines so a missing or failing decide helper reads as "ask".
"""
import json
import os
import pathlib
import re
import subprocess

SKILL_PATH = pathlib.Path(__file__).parent.parent / "skills" / "retro" / "SKILL.md"


def _text():
    return SKILL_PATH.read_text(encoding="utf-8")


def _section(text, heading):
    """Return the body of a '### <heading>' section, up to the next ### heading."""
    m = re.search(
        r"^### " + re.escape(heading) + r".*?$(.*?)(?=^### |\Z)",
        text,
        re.M | re.S,
    )
    assert m, f"retro SKILL.md has no '### {heading}' section"
    return m.group(1)


def _step_1b_block():
    body = _section(_text(), "Step 1b — Decide the save mode")
    blocks = re.findall(r"```bash\n(.*?)```", body, re.S)
    assert len(blocks) == 1, "Step 1b must hold exactly one bash block"
    return blocks[0]


def test_ship_is_the_only_trigger():
    text = _text()
    args = text[text.index("## Arguments"):text.index("## Procedure")]
    assert "`--ship`" in args
    assert "whole argument" in args
    assert "Without it, `MODE=ask`" in args
    body = _section(text, "Step 1b — Decide the save mode")
    assert body.lstrip().startswith("Without `--ship`, set `MODE=ask`, run nothing here")


def test_step_1b_runs_decide_and_only_exact_auto_counts():
    block = _step_1b_block()
    assert 'python3 "$HOOKS/retro_autosave.py" decide < /dev/null' in block
    body = _section(_text(), "Step 1b — Decide the save mode")
    assert "`MODE=auto` only when the output is exactly one JSON line whose `mode` is `auto`" in body
    assert "Anything else" in body and "is `MODE=ask`" in body


def test_step_1b_comes_before_step_2():
    text = _text()
    assert text.index("### Step 1 — Read config") < text.index("### Step 1b — Decide the save mode") \
        < text.index("### Step 2 — Validate vault access")


def _fallback_lines():
    """The block's last two lines: everything after HOOKS is resolved."""
    lines = [line for line in _step_1b_block().splitlines() if line.strip()]
    tail = lines[-2:]
    assert tail[0].startswith('if ! test -f "$HOOKS/retro_autosave.py"')
    assert tail[1].startswith('python3 "$HOOKS/retro_autosave.py" decide')
    return "\n".join(tail) + "\n"


def _run_tail(hooks_dir):
    env = dict(os.environ, HOOKS=str(hooks_dir))
    result = subprocess.run(["bash", "-c", _fallback_lines()], env=env,
                            capture_output=True, text=True, timeout=30,
                            stdin=subprocess.DEVNULL)
    return result


def test_missing_helper_reads_as_ask_and_exits_0(tmp_path):
    result = _run_tail(tmp_path)
    assert result.returncode == 0
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"mode": "ask", "reason": "no-decide-helper",
                                    "n": None, "stamps": None}


def test_failing_helper_reads_as_ask(tmp_path):
    (tmp_path / "retro_autosave.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
    result = _run_tail(tmp_path)
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["mode"] == "ask"
    assert json.loads(lines[0])["reason"] == "decide-failed"


def test_helper_output_passes_through(tmp_path):
    (tmp_path / "retro_autosave.py").write_text(
        'import json, sys\nassert sys.argv[1:] == ["decide"]\n'
        'print(json.dumps({"mode": "auto", "reason": "rate-high", "n": 120, "stamps": 118}))\n',
        encoding="utf-8")
    result = _run_tail(tmp_path)
    assert result.returncode == 0
    assert [json.loads(x) for x in result.stdout.strip().splitlines()] == [
        {"mode": "auto", "reason": "rate-high", "n": 120, "stamps": 118}]


def test_step_6_auto_skips_preview_and_question():
    body = _section(_text(), "Step 6 — Show preview and ask for edits")
    auto = body[:body.index("**`MODE=ask`:**")]
    assert "**`MODE=auto` (from Step 1b):** do not print the preview and do not ask" in auto
    assert "go straight to Step 7" in auto
    assert "discovery-errors warning" in auto
    # The save/edit/cancel prompt stays, under MODE=ask only.
    ask = body[body.index("**`MODE=ask`:**"):]
    assert "- **save** as-is" in ask


def test_step_7_5_auto_files_without_asking_except_three_kinds():
    body = _section(_text(), "Step 7.5 — Classify and file process improvements")
    m = re.search(r"\*\*`MODE=auto` \(from Step 1b\):\*\*(.*?)\n\n", body, re.S)
    assert m, "Step 7.5 has no MODE=auto paragraph"
    auto = m.group(1)
    assert "file every item as proposed, with no question" in auto
    for kind in ("adds a hook", "`CLAUDE.md`", "`AGENTS.md`", "global rule", "`settings.json`"):
        assert kind in auto, kind
    assert "still go through `AskUserQuestion`" in auto
    assert "gh issue list --repo <owner/repo> --state open --search" in auto
    assert "pass the same `--repo` to `gh issue create`" in auto
    assert "Every item is still traced in step 4 and the gate clears in step 5" in auto


def test_gate_steps_are_not_conditioned_on_mode():
    text = _text()
    step7 = _section(text, "Step 7 — Generate filename and write")
    assert "mark_retro_classification_pending" in step7
    assert "MODE" not in step7
    clear = _section(text, "Step 7.5 — Classify and file process improvements")
    assert "clear_retro_classification_pending" in clear


def test_step_7_6_queues_lessons_in_both_modes():
    body = _section(_text(), "Step 7.6 — Queue the lesson update")
    assert "retro_rollup.py\" update --note" in body
    assert "MODE" not in body


def test_step_8_names_the_decision_in_auto_mode():
    body = _section(_text(), "Step 8 — Confirm")
    assert "In `MODE=auto`" in body
    assert "Saved without a prompt: <reason> (<stamps> of <n> plain saves in 60 days)" in body
