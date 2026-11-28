"""Generate the six synthetic SessionEnd replay transcripts."""

import argparse
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


CWD = "/workspace/obsidian-brain"
START = datetime(2000, 12, 31, tzinfo=timezone.utc)


def synthetic_uuid(session, serial):
    return f"00000000-{session:04d}-4000-8000-{serial:012d}"


def message(role, content, **fields):
    return {"type": role, "message": {"role": role, "content": content}, **fields}


def transcript(session, turns, minutes, cwd):
    rows = [{"type": "attachment", "attachment": {"type": "directory", "path": cwd}}]
    for turn in range(1, turns + 1):
        prompt = f"synthetic user message {turn}"
        content = prompt if turn % 2 else [{"type": "text", "text": prompt}]
        prompt_id = synthetic_uuid(session, 1000 + turn)
        rows.append(message("user", content, promptId=prompt_id))
        if turn == 1:
            rows.extend([
                {"type": "permission-mode", "permissionMode": "default"},
                {"type": "file-history-snapshot", "snapshot": {"trackedFileBackups": {}}},
                {"type": "custom-title", "customTitle": "synthetic title"},
                {"type": "agent-name", "agentName": "synthetic agent"},
                {"type": "pr-link", "prNumber": 1, "prRepository": "synthetic/example"},
                {"type": "queue-operation", "operation": "dequeue"},
            ])
        if turn == turns:
            rows.append(message("assistant", [
                {"type": "thinking", "thinking": "synthetic thought"},
                {"type": "tool_use", "id": "synthetic-tool-1", "name": "Read",
                 "input": {"file_path": f"{cwd}/example.txt"}},
            ], promptId=prompt_id))
            rows.append(message("user", [
                {"type": "tool_result", "tool_use_id": "synthetic-tool-1",
                 "content": "synthetic tool result"},
            ], promptId=prompt_id, isMeta=True))
        rows.append(message("assistant", [
            {"type": "text", "text": f"synthetic assistant message {turn}"},
        ], promptId=prompt_id))
    rows.extend([
        {"type": "system", "subtype": "stop_hook_summary", "hookCount": 0},
        {"type": "system", "subtype": "turn_duration", "durationMs": 1000},
        {"type": "last-prompt", "lastPrompt": f"synthetic user message {turns}"},
    ])

    parent = None
    for index, row in enumerate(rows):
        elapsed = minutes * 60 * index // (len(rows) - 1)
        row["timestamp"] = (START + timedelta(seconds=elapsed)).strftime("%Y-%m-%dT%H:%M:%SZ")
        row["sessionId"] = synthetic_uuid(0, session)
        if row["type"] in {"attachment", "user", "assistant", "system"}:
            row.update(uuid=synthetic_uuid(session, index + 1), parentUuid=parent,
                       cwd=cwd, gitBranch="synthetic", entrypoint="cli",
                       isSidechain=False, userType="external", version="0.0.0")
            parent = row["uuid"]
        if row["type"] == "assistant":
            row["requestId"] = f"synthetic-request-{index}"
    return rows


def serialize(rows):
    return "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode("utf-8")


def _capture_module():
    path = Path(__file__).resolve().parents[3] / "scripts" / "dev-test" / "capture-jsonl-fixture.py"
    spec = importlib.util.spec_from_file_location("capture_jsonl_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def truncate(rows, head):
    # Build the marker with the capture script's own code path.
    # The six tail rows start with the tool call in the final turn.
    built = _capture_module()._build_truncated(rows, head, 6, len(rows), len(serialize(rows)))
    for row in built:
        if row.get("type") == "truncated":
            row["captured_at"] = "2001-01-03T00:00:00Z"  # builder uses now()
    return built


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent)
    out = parser.parse_args().out
    out.mkdir(parents=True, exist_ok=True)

    # name, session number, cwd, user prompts, minutes, retained head rows (if truncated)
    cases = [
        ("long-session-above-threshold", 1, CWD, 3, 1841, None),
        ("long-session-truncated", 2, CWD, 3, 1841, 2),
        ("short-session-14msg-truncated", 3, CWD, 14, 3, 2),
        ("short-session-5msg-truncated", 4, CWD, 5, 2, 1),
        ("worktree-deleted-a", 5, CWD + "--issue-a", 2, 4, None),
        ("worktree-deleted-b", 6, CWD + "--issue-b", 2, 6, None),
    ]
    for name, session, cwd, turns, minutes, head in cases:
        rows = transcript(session, turns, minutes, cwd)
        if head is not None:
            rows = truncate(rows, head)
        (out / f"{name}.jsonl").write_bytes(serialize(rows))


if __name__ == "__main__":
    main()
