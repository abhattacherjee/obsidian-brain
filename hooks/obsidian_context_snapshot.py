#!/usr/bin/env python3
"""
obsidian_context_snapshot.py -- PreCompact hook for obsidian-brain plugin.

Captures a snapshot of the current session context before compaction or
context clear, writing it to the Obsidian vault. Uses raw message extraction
(no claude -p call) to avoid timing issues. Always exits 0.
"""

from __future__ import annotations

import datetime
import json
import os
import sys

# ---------------------------------------------------------------------------
# Import shared utilities
# ---------------------------------------------------------------------------

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# An import failure must still exit 0 and leave a hook-log line (#371).
try:
    from obsidian_utils import (  # noqa: E402
        is_capture_worker,
        _first_seen_date,
        _hook_payload_codex_reason,
        claim_hook_run,
        escape_wikilinks,
        extract_assistant_messages,
        extract_session_metadata,
        extract_user_messages,
        load_config,
        make_filename,
        read_transcript,
        release_hook_run,
        scrub_secrets,
        slugify,
        write_vault_note,
    )
except Exception as _exc:  # noqa: BLE001
    import hook_bootstrap as _boot  # noqa: E402
    _boot.log_import_failure("PreCompact", _exc)
    sys.exit(0)


# ---------------------------------------------------------------------------
# Snapshot body construction
# ---------------------------------------------------------------------------


def _build_snapshot_body(
    user_msgs: list[str],
    metadata: dict,
    trigger: str,
    assistant_msgs: list[str] | None = None,
) -> str:
    """Build the snapshot note body from raw message data.

    Emits a trailing ``## Last messages (raw)`` section with alternating
    ``**User:**`` / ``**Assistant:**`` lines so that the shared raw-fallback
    parser in ``upgrade_unsummarized_note()`` can summarize a snapshot even
    when its JSONL transcript is no longer available (e.g. the session has
    been closed and the transcript garbage-collected).
    """
    if assistant_msgs is None:
        assistant_msgs = []
    sections: list[str] = []
    project = metadata.get("project", "unknown")

    # Last 10 user messages as context summary
    recent = user_msgs[-10:] if len(user_msgs) > 10 else user_msgs

    sections.append("## What was happening")
    sections.append(
        f"Context snapshot for **{project}** triggered by `{trigger}`. "
        f"Session had {len(user_msgs)} user message(s).\n"
    )
    sections.append("Recent user messages:")
    for i, msg in enumerate(recent, 1):
        snippet = scrub_secrets(msg)[:300].replace("\n", " ")
        sections.append(f"{i}. {snippet}")
    sections.append("")

    sections.append("## Key context that may be lost")
    branch = metadata.get("git_branch", "")
    duration = metadata.get("duration_minutes", 0)
    sections.append(f"- **Project:** {project}")
    if branch:
        sections.append(f"- **Branch:** {branch}")
    sections.append(f"- **Duration so far:** {duration} min")
    errors = metadata.get("errors", [])
    if errors:
        sections.append("- **Recent errors:**")
        for e in errors[:5]:
            sections.append(f"  - {e}")
    sections.append("")

    sections.append("## Uncommitted work")
    files = metadata.get("files_touched", [])
    if files:
        for f in files[:30]:
            sections.append(f"- `{f}`")
    else:
        sections.append("No file modifications detected.")
    sections.append("")

    # Raw-fallback section: interleave last N user + assistant messages so
    # upgrade_unsummarized_note() can summarize from this file alone when
    # the JSONL transcript is gone. Matches the section header consumed by
    # the shared parser in obsidian_utils.py.
    _RAW_TAIL = 6
    recent_users = user_msgs[-_RAW_TAIL:] if len(user_msgs) > _RAW_TAIL else user_msgs
    recent_asst = assistant_msgs[-_RAW_TAIL:] if len(assistant_msgs) > _RAW_TAIL else assistant_msgs
    sections.append("## Last messages (raw)")
    # Alternate as best we can — some sessions are user-heavy or assistant-heavy.
    max_len = max(len(recent_users), len(recent_asst))
    for i in range(max_len):
        if i < len(recent_users):
            clean = scrub_secrets(recent_users[i])[:800].replace("\n", " ")
            sections.append(f"**User:** {clean}")
            sections.append("")
        if i < len(recent_asst):
            clean = scrub_secrets(recent_asst[i])[:800].replace("\n", " ")
            sections.append(f"**Assistant:** {clean}")
            sections.append("")

    # The body is built from message text, which can hold `[[` (bash tests,
    # quoted note links). Unescaped, Obsidian turns them into links to notes
    # that do not exist (#438). The session note path escapes the same way.
    return escape_wikilinks("\n".join(sections))


def _build_snapshot_note(
    session_id: str,
    metadata: dict,
    body: str,
    trigger: str,
    date_str: str | None = None,
    *,
    captured_at: str | None = None,
) -> str:
    """Construct full snapshot note with YAML frontmatter.

    ``date_str`` is the snapshot's own ``date:``; if omitted, today() is
    used. The ``source_session_note`` backlink does not use it: it names the
    parent by ``_first_seen_date(session_id)``, the date SessionEnd uses.
    """
    if date_str is None:
        date_str = datetime.date.today().isoformat()
    project = metadata.get("project", "unknown")
    project_slug = slugify(project)
    # Derive the parent session note's filename stem via the same helper the
    # session log uses, so the backlink can never drift from the real file.
    # Name the parent by the session's first-seen date, as SessionEnd does,
    # not by today: a session that crosses midnight would otherwise link a
    # note that never exists (#438, same drift #101 fixed elsewhere).
    parent_filename = make_filename(_first_seen_date(session_id), project_slug, session_id)
    parent_stem = parent_filename[:-3] if parent_filename.endswith(".md") else parent_filename

    tags = [
        "claude/snapshot",
        f"claude/project/{project_slug}",
        "claude/auto",
    ]

    fm_lines = [
        "---",
        "type: claude-snapshot",
        f"date: {date_str}",
        *([f"captured_at: {captured_at}"] if captured_at is not None else []),
        f"session_id: {session_id}",
        f"project: {project}",
        f"trigger: {trigger}",
        "tags:",
        *[f"  - {t}" for t in tags],
        "status: auto-logged",
        f'source_session_note: "[[{parent_stem}]]"',
        "---",
    ]

    title = f"# Context Snapshot: {project}"
    if metadata.get("git_branch"):
        title += f" ({metadata['git_branch']})"

    return "\n".join(fm_lines) + "\n\n" + title + "\n\n" + body + "\n"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    try:
        _run()
    except Exception as exc:
        print(f"[obsidian-brain] context-snapshot unexpected error: {exc}", file=sys.stderr)
    sys.exit(0)


def _run() -> None:
    # #425: a capture worker's own `claude -p` session takes no snapshot.
    if is_capture_worker():
        return

    # 1. Read hook input from stdin
    try:
        raw = sys.stdin.read(1_000_000)
        hook_input = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"[obsidian-brain] invalid stdin JSON: {exc}", file=sys.stderr)
        return

    if not isinstance(hook_input, dict):
        return
    codex_reason = _hook_payload_codex_reason(hook_input)
    if codex_reason:
        print(f"[obsidian-brain] PreCompact outcome=SKIPPED_CODEX_HOST reason={codex_reason}", file=sys.stderr)
        return

    session_id = hook_input.get("session_id", "")
    cwd = hook_input.get("cwd", "")
    transcript_path = hook_input.get("transcript_path", "")
    source = hook_input.get("source", "compact")

    # Validate transcript_path stays inside ~/.claude/projects/
    if transcript_path:
        allowed_root = os.path.realpath(os.path.expanduser("~/.claude/projects"))
        if not os.path.realpath(transcript_path).startswith(allowed_root + os.sep):
            print("[obsidian-brain] transcript_path outside ~/.claude/projects, skipping", file=sys.stderr)
            return

    if not session_id or not transcript_path:
        print("[obsidian-brain] missing session_id or transcript_path, skipping", file=sys.stderr)
        return

    if not claim_hook_run("PreCompact", session_id):
        print("[obsidian-brain] snapshot skipped: sibling plugin already handled this compact", file=sys.stderr)
        return

    # #425: the mod runs a capture batch at the next turn end, interval or not.
    try:
        import capture_state

        capture_state.set_flush(session_id)
    except Exception as exc:  # capture never breaks the snapshot
        print(f"[obsidian-brain] capture flush failed: {exc}", file=sys.stderr)

    # 2. Load config
    config = load_config()
    vault_path = config.get("vault_path", "")
    if not vault_path:
        print("[obsidian-brain] no vault_path configured, skipping", file=sys.stderr)
        return

    sessions_folder = config.get("sessions_folder", "claude-sessions")

    # 3. Check if snapshots enabled for this trigger source
    if source in ("compact", "auto"):
        if not config.get("snapshot_on_compact", True):
            print("[obsidian-brain] snapshot_on_compact disabled, skipping", file=sys.stderr)
            return
        trigger = "compact"
    elif source == "clear":
        if not config.get("snapshot_on_clear", True):
            print("[obsidian-brain] snapshot_on_clear disabled, skipping", file=sys.stderr)
            return
        trigger = "clear"
    else:
        trigger = source

    # 4. Read transcript and extract data
    messages = read_transcript(transcript_path)
    if not messages:
        print("[obsidian-brain] empty transcript, skipping snapshot", file=sys.stderr)
        return

    user_msgs = extract_user_messages(messages)
    assistant_msgs = extract_assistant_messages(messages)
    metadata = extract_session_metadata(messages, cwd)

    # 5. Build snapshot note.
    # Compute date_str + hhmmss together so the snapshot's `date:` and its
    # filename (which embeds both) share one clock read — no midnight-rollover
    # skew inside one run. The parent backlink uses _first_seen_date (#438).
    now = datetime.datetime.now()
    date_str = now.date().isoformat()
    hhmmss = now.strftime("%H%M%S")
    project_slug = slugify(metadata.get("project", "session"))

    body = _build_snapshot_body(user_msgs, metadata, trigger,
                                assistant_msgs=assistant_msgs)
    content = _build_snapshot_note(
        session_id, metadata, body, trigger, date_str=date_str,
        captured_at=now.astimezone().isoformat(timespec="seconds"),
    )

    # 6. Write to vault with -snapshot-<HHMMSS> suffix (seconds-resolution avoids
    # collisions between multiple /compact invocations in the same day).
    filename = make_filename(date_str, project_slug, session_id, suffix=f"-snapshot-{hhmmss}")

    snapshot_written = False
    try:
        result = write_vault_note(vault_path, sessions_folder, filename, content)
        if result is None:
            snapshot_written = True
            print(f"[obsidian-brain] snapshot written: {filename}", file=sys.stderr)
        else:
            print(f"[obsidian-brain] failed to write snapshot: {result}", file=sys.stderr)
    finally:
        # Release the dedup lock if the snapshot did not land, so a sibling
        # install or a re-fire can still produce it — a transient write error
        # must not let the suppressed sibling's claim strand the snapshot for
        # the TTL window. Mirrors the SessionEnd release-on-failure guarantee.
        if not snapshot_written:
            release_hook_run("PreCompact", session_id)


if __name__ == "__main__":
    main()
