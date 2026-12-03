"""Snapshot summary inputs are bounded by the conversation at capture time."""

import datetime
import hashlib
import json
import time
from pathlib import Path

import pytest

import obsidian_context_snapshot as snapshot
import obsidian_utils as utils


@pytest.fixture
def transcript(tmp_path, monkeypatch):
    path = tmp_path / "session.jsonl"
    monkeypatch.setattr(utils, "find_transcript_jsonl", lambda session_id: path)
    return path


def _record(role, text, timestamp=None):
    entry = {"type": role, "message": {"content": text}}
    if timestamp is not None:
        entry["timestamp"] = timestamp
    return json.dumps(entry) + "\n"


@pytest.fixture
def three_days(transcript):
    transcript.write_text("".join(
        _record(role, f"{role}-work-day-{day}", f"2026-11-{25 + day}T12:00:00Z")
        for day in (1, 2, 3) for role in ("user", "assistant")
    ), encoding="utf-8")
    return transcript


def _write_snapshot(path, captured_at=None):
    capture_line = f"captured_at: {captured_at}\n" if captured_at is not None else ""
    path.write_text(
        "---\ntype: claude-snapshot\nsession_id: shared\n"
        f"{capture_line}---\n## Last messages (raw)\n"
        "**User:** saved user\n**Assistant:** saved assistant\n",
        encoding="utf-8",
    )
    return path


def _prepare(note):
    return utils._prepare_note_for_summary(str(note), str(note.parent), "sessions", "project")


def test_upgrading_two_snapshots_of_one_session_uses_each_capture_time(tmp_path, three_days):
    # Both names point to a later date. The offset timestamp in the note wins.
    for day in (1, 2):
        note = _write_snapshot(
            tmp_path / f"2026-12-01-project-ab12-snapshot-00000{day}.md",
            f'"2026-11-{25 + day}T05:00:00-07:00"',
        )
        prepared = _prepare(note)
        assert prepared["ok"]
        for role in ("user", "assistant"):
            assert prepared[f"{role}_msgs"] == [
                f"{role}-work-day-{n}" for n in range(1, day + 1)
            ]


def test_until_none_and_cut_after_eof_keep_whole_transcript(three_days):
    expected = [f"user-work-day-{day}" for day in (1, 2, 3)]
    full = utils.parse_full_transcript(three_days, until=None)
    assert full["user_msgs"] == expected
    assert full.get("first_ts") == "2026-11-26T12:00:00+00:00"
    assert full.get("last_ts") == "2026-11-28T12:00:00+00:00"
    assert full["warnings"] == []
    assert utils.parse_full_transcript(three_days) == full
    after = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
    assert utils.parse_full_transcript(three_days, until=after) == full


def test_session_note_uses_the_full_conversation(tmp_path, three_days):
    note = tmp_path / "session.md"
    note.write_text(
        "---\ntype: claude-session\nsession_id: shared\ncaptured_at: 2026-11-26T12:00:00Z\n---\n",
        encoding="utf-8",
    )
    assert _prepare(note)["user_msgs"] == [f"user-work-day-{day}" for day in (1, 2, 3)]


def test_budget_uses_pre_cut_tail(transcript):
    lines = [
        _record("user", f"work-{second:02}", f"2026-11-28T12:00:{second:02}Z")
        for second in range(30)
    ]
    transcript.write_bytes("".join(lines).encode())
    until = datetime.datetime(2026, 11, 28, 12, 0, 15, tzinfo=datetime.timezone.utc)
    parsed = utils.parse_full_transcript(transcript, max_bytes=4 * len(lines[0]), until=until)
    assert parsed["truncated"]
    assert parsed["user_msgs"] == ["work-00", "work-01", "work-14", "work-15"]
    assert parsed.get("last_ts") == until.isoformat()
    ignored = len("".join(lines[16:]).encode())
    warning = f"Transcript cut at snapshot capture time {until.isoformat()}: {ignored} later bytes ignored."
    assert warning in parsed["warnings"]


def test_malformed_and_undated_records_do_not_end_or_reopen_range(transcript):
    lines = [
        "bad json\n",
        _record("user", "undated"),
        _record("user", "unparseable", "not a time"),
        _record("user", "still before", "2026-11-28T11:59:59.900Z"),
        '{"type": "progress", "timestamp": "2026-11-28T12:00:00Z"}\n',
        _record("user", "after", "2026-11-28T12:00:01Z"),
        "also bad\n",
        _record("user", "out of order", "2026-11-28T10:00:00Z"),
    ]
    transcript.write_text("".join(lines), encoding="utf-8")
    until = datetime.datetime(2026, 11, 28, 12, tzinfo=datetime.timezone.utc)
    parsed = utils.parse_full_transcript(transcript, until=until)
    assert parsed["user_msgs"] == ["undated", "unparseable", "still before"]
    assert parsed.get("first_ts") == "2026-11-28T11:59:59.900000+00:00"
    assert parsed.get("last_ts") == until.isoformat()
    assert any(w.startswith("1 malformed JSONL line") for w in parsed["warnings"])


def test_timestamp_bounds_ignore_records_dropped_by_byte_budget(transcript):
    head = _record("user", "head")
    tail = _record("user", "tail")
    middle = _record("assistant", "middle", "2026-11-28T12:00:00Z")
    transcript.write_text(head + middle + tail, encoding="utf-8")
    parsed = utils.parse_full_transcript(transcript, max_bytes=len(head) + len(tail))
    assert parsed["user_msgs"] == ["head", "tail"]
    assert parsed["assistant_msgs"] == []
    assert {"first_ts", "last_ts"} <= parsed.keys()
    assert parsed.get("first_ts") is parsed.get("last_ts") is None


def test_empty_result_includes_timestamp_bounds(transcript):
    parsed = utils.parse_full_transcript(transcript)  # Missing file.
    assert {"first_ts", "last_ts"} <= parsed.keys()
    assert parsed.get("first_ts") is parsed.get("last_ts") is None


@pytest.fixture
def denver_tz(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "America/Denver")
        time.tzset()
        yield
    time.tzset()


def test_filename_fallback_uses_end_of_local_second(tmp_path, transcript, denver_tz):
    note = _write_snapshot(tmp_path / "2026-11-28-x-ab12-snapshot-093442.md", "invalid")
    cutoff = utils._snapshot_capture_time(note.read_text().splitlines(), str(note))
    assert cutoff.astimezone(datetime.timezone.utc) == datetime.datetime(
        2026, 11, 28, 16, 34, 42, 999999, tzinfo=datetime.timezone.utc,
    )
    transcript.write_text(
        _record("user", "same second", "2026-11-28T16:34:42.500Z")
        + _record("user", "next second", "2026-11-28T16:34:43.100Z"),
        encoding="utf-8",
    )
    assert _prepare(note)["user_msgs"] == ["same second"]


def test_no_capture_time_uses_raw_section_without_parsing(tmp_path, three_days, monkeypatch):
    note = _write_snapshot(tmp_path / "renamed.md")
    with note.open("a", encoding="utf-8") as f:
        f.write("captured_at: 2026-12-01T12:00:00Z\n")

    def unexpected_parse(*args, **kwargs):
        pytest.fail("Undated snapshot tried to read the full transcript")

    monkeypatch.setattr(utils, "parse_full_transcript", unexpected_parse)
    prepared = _prepare(note)
    assert prepared["source"] == "raw note (no capture time)"
    assert prepared["user_msgs"] == ["saved user"]
    assert prepared["assistant_msgs"] == ["saved assistant"]
    assert utils.prepare_summary_input(str(note)) == f"RAW_OK:{note}"


def test_cut_before_first_record_uses_empty_jsonl_fallback(tmp_path, three_days):
    note = _write_snapshot(tmp_path / "early.md", "2026-11-01T12:00:00Z")
    prepared = _prepare(note)
    assert prepared["source"] == "raw note (JSONL found but empty)"
    assert prepared["user_msgs"] == ["saved user"]
    assert prepared["warnings"]


def test_prepared_files_are_per_note_and_keep_their_own_messages(tmp_path, three_days, monkeypatch):
    monkeypatch.setattr(utils, "RAW_NOTE_MAX_TURNS", 2)
    monkeypatch.setattr(utils, "_ensure_secure_dir", lambda: str(tmp_path))
    paths = []
    for day in (2, 3):
        # The field is in the first 30 lines, even if the closing fence falls later.
        note = tmp_path / f"snapshot-{day}.md"
        note.write_text(
            "---\ntype: claude-snapshot\nsession_id: shared\n" + "\n" * 20
            + f"captured_at: 2026-11-{25 + day}T12:00:00Z\n" + "\n" * 10 + "---\n",
            encoding="utf-8",
        )
        result = utils.prepare_summary_input(str(note))
        prefix, temp_path, original_path = result.split(":", 2)
        assert prefix == "JSONL_PREPPED"
        assert original_path == str(note)
        digest = hashlib.sha256(str(note).encode()).hexdigest()[:8]
        assert Path(temp_path).name == f"prep-shared-{digest}.md"
        paths.append(Path(temp_path))
    assert paths[0] != paths[1]
    assert "work-day-2" in paths[0].read_text()
    assert "work-day-3" not in paths[0].read_text()
    assert "work-day-3" in paths[1].read_text()


def test_hook_writes_capture_time_after_date(monkeypatch):
    monkeypatch.setattr(snapshot, "_first_seen_date", lambda session_id: "2026-11-26")
    note = snapshot._build_snapshot_note(
        "shared", {}, "", "compact", date_str="2026-11-28",
        captured_at="2026-11-28T09:34:42-07:00",
    )
    assert "\ndate: 2026-11-28\ncaptured_at: 2026-11-28T09:34:42-07:00\n" in note


def test_aware_parser_handles_naive_epoch_and_invalid_values():
    utc = datetime.timezone.utc
    assert utils._parse_ts_aware("2026-11-28T12:00:00") == datetime.datetime(2026, 11, 28, 12, tzinfo=utc)
    assert utils._parse_ts_aware("0") == datetime.datetime(1970, 1, 1, tzinfo=utc)
    for invalid in (None, 123, {}, "garbage", "1e999"):
        assert utils._parse_ts_aware(invalid) is None
