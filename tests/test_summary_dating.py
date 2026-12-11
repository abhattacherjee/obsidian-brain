"""Summary input cutoffs, generation timestamps, and local session dates."""

import datetime
import hashlib
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace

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


@pytest.mark.parametrize(("fraction", "microsecond"), [("", 999999), (".500", 500000)])
def test_captured_at_cut_keeps_same_second_record(tmp_path, transcript, fraction, microsecond):
    note = _write_snapshot(tmp_path / "snapshot.md", f"2026-11-28T09:34:42{fraction}-07:00")
    cutoff = utils._snapshot_capture_time(note.read_text(encoding="utf-8").splitlines(), str(note))
    assert cutoff is not None
    assert cutoff.microsecond == microsecond
    transcript.write_text(
        _record("user", "same second", "2026-11-28T16:34:42.500Z")
        + _record("user", "next second", "2026-11-28T16:34:43.000Z"),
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


def test_snapshot_run_writes_capture_time_matching_date_and_filename(
    tmp_path, tmp_vault, mock_config, monkeypatch, denver_tz,
):
    class FixedDateTime(datetime.datetime):
        @classmethod
        def now(cls):
            return cls(2026, 11, 28, 23, 59, 58, 500000)

    monkeypatch.setattr(snapshot, "datetime", SimpleNamespace(datetime=FixedDateTime, date=datetime.date))
    monkeypatch.setattr(snapshot, "load_config", lambda: mock_config)
    monkeypatch.delenv(utils.WORKER_ENV_VAR, raising=False)

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    transcript = home / ".claude" / "projects" / "test-project" / "shared.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(_record("user", "Save my work", "2026-11-29T06:59:57Z"), encoding="utf-8")
    payload = {"session_id": "shared", "transcript_path": str(transcript)}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    snapshot._run()

    note, = (tmp_vault / "claude-sessions").glob("*.md")
    content = note.read_text(encoding="utf-8")
    captured_at = utils.parse_frontmatter_field(content, "captured_at")
    assert captured_at is not None
    instant = datetime.datetime.fromisoformat(captured_at)
    assert instant.utcoffset() is not None
    local = instant.astimezone()
    assert local.date().isoformat() == utils.parse_frontmatter_field(content, "date")
    assert note.name.endswith(f"-snapshot-{local:%H%M%S}.md")


def test_aware_parser_handles_naive_epoch_and_invalid_values():
    utc = datetime.timezone.utc
    assert utils._parse_ts_aware("2026-11-28T12:00:00") == datetime.datetime(2026, 11, 28, 12, tzinfo=utc)
    assert utils._parse_ts_aware("0") == datetime.datetime(1970, 1, 1, tzinfo=utc)
    for invalid in (None, 123, {}, "garbage", "1e999"):
        assert utils._parse_ts_aware(invalid) is None


SUMMARY_TITLE = "Fixed the login bug and deployed to production."
SUMMARY_BODY = f"## Summary\n{SUMMARY_TITLE}\nFollowed up on the deployment.\n"
SUMMARY = SUMMARY_BODY + "\n## Key Decisions\n- Used JWT for session management.\n"
MULTI_DAY_SPAN = "2026-09-07 to 2026-09-10"


@pytest.fixture
def session_note(sample_unsummarized_note, monkeypatch):
    note = sample_unsummarized_note.with_name("2026-09-07-test-project-ef01.md")
    note.write_text(
        sample_unsummarized_note.read_text(encoding="utf-8").replace("2026-04-10", "2026-09-07"),
        encoding="utf-8",
    )
    sample_unsummarized_note.unlink()
    # The shared fixture in conftest.py already redirects the vault index.
    monkeypatch.setattr(utils, "_get_session_id_fast", lambda: "test-summary-dating")
    return note


def _write_timestamps(transcript, first, last):
    transcript.write_text(
        _record("user", "first", first) + _record("assistant", "last", last),
        encoding="utf-8",
    )


def _upgrade(note, tmp_vault, summary=SUMMARY):
    result = utils.upgrade_note_with_summary(
        str(note), summary, str(tmp_vault), "claude-sessions", "test-project", "test",
    )
    assert result.startswith("Upgraded "), result
    return note.read_text(encoding="utf-8")


def _assert_generated_at(content):
    frontmatter = content.split("---\n", 2)[1]
    generated_at = utils.parse_frontmatter_field(frontmatter, "generated_at")
    assert generated_at is not None
    instant = datetime.datetime.fromisoformat(generated_at)
    assert instant.utcoffset() is not None
    assert generated_at == instant.astimezone().isoformat(timespec="seconds")
    return frontmatter


def test_single_day_summary_has_generation_time_only(session_note, tmp_vault, transcript, denver_tz):
    _write_timestamps(transcript, "2026-09-07T20:00:00Z", "2026-09-07T22:00:00Z")

    content = _upgrade(session_note, tmp_vault)

    assert "date_span:" not in _assert_generated_at(content)
    assert "> Spans" not in content


@pytest.mark.parametrize("summary", [SUMMARY, SUMMARY_BODY], ids=["with-next-section", "summary-only"])
def test_multi_day_summary_ends_with_local_span(
    session_note, tmp_vault, transcript, denver_tz, monkeypatch, summary,
):
    _write_timestamps(transcript, "2026-09-08T01:00:00Z", "2026-09-10T20:00:00Z")

    def find_transcript(session_id):
        assert session_id == "unsummarized-session-id"
        return transcript

    monkeypatch.setattr(utils, "find_transcript_jsonl", find_transcript)
    content = _upgrade(session_note, tmp_vault, summary)

    frontmatter = _assert_generated_at(content)
    assert f'date_span: "{MULTI_DAY_SPAN}"' in frontmatter.splitlines()
    assert "date: 2026-09-07" in frontmatter.splitlines()
    summary_block = content.split("## Summary\n", 1)[1].split("\n## ", 1)[0]
    lines = summary_block.rstrip().splitlines()
    assert lines[0] == SUMMARY_TITLE
    assert lines[-2] == ""
    assert lines[-1] == (
        f"> Spans {MULTI_DAY_SPAN}. This summary covers the whole session, not only 2026-09-07."
    )
    assert content.count("> Spans") == 1


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        ("2026-09-08T01:00:00Z", "2026-09-08T05:00:00Z", None),
        ("2026-09-07T20:00:00Z", "2026-09-08T08:00:00Z", "2026-09-07 to 2026-09-08"),
        ("2026-09-08T01:00:00Z", "2026-09-10T20:00:00Z", MULTI_DAY_SPAN),
    ],
    ids=["same-local-day", "next-local-day", "multi-day"],
)
def test_transcript_date_span_uses_local_dates(transcript, denver_tz, first, last, expected):
    _write_timestamps(transcript, first, last)
    assert utils._transcript_date_span("session") == expected


def test_reupgrade_replaces_dating_fields_and_clears_stale_span(
    session_note, tmp_vault, transcript, denver_tz,
):
    _write_timestamps(transcript, "2026-09-07T20:00:00Z", "2026-09-10T20:00:00Z")
    _upgrade(session_note, tmp_vault)
    _write_timestamps(transcript, "2026-09-07T20:00:00Z", "2026-09-09T20:00:00Z")

    content = _upgrade(session_note, tmp_vault)

    frontmatter = _assert_generated_at(content)
    assert frontmatter.count("\ngenerated_at:") == 1
    assert frontmatter.count("\ndate_span:") == 1
    assert 'date_span: "2026-09-07 to 2026-09-09"' in frontmatter
    assert content.count("> Spans") == 1
    assert MULTI_DAY_SPAN not in content

    _write_timestamps(transcript, "2026-09-07T20:00:00Z", "2026-09-07T22:00:00Z")
    content = _upgrade(session_note, tmp_vault)
    assert "date_span:" not in _assert_generated_at(content)
    assert "> Spans" not in content


def test_snapshot_summary_has_generation_time_only(session_note, tmp_vault, transcript, denver_tz):
    session_note.write_text(
        session_note.read_text(encoding="utf-8").replace("type: claude-session", "type: claude-snapshot"),
        encoding="utf-8",
    )
    _write_timestamps(transcript, "2026-09-07T20:00:00Z", "2026-09-10T20:00:00Z")

    content = _upgrade(session_note, tmp_vault)

    assert "date_span:" not in _assert_generated_at(content)
    assert "> Spans" not in content


def test_transcript_date_span_reads_both_ends_of_large_file(transcript, denver_tz):
    transcript.write_text(
        "not JSON\n"
        + _record("user", "first", "2026-09-07T20:00:00Z")
        + _record("user", "x" * (512 * 1024), "2026-09-08T20:00:00Z")
        + _record("assistant", "last", "2026-09-10T20:00:00Z")
        + '["not a record"]\n{"timestamp": "invalid"}\n',
        encoding="utf-8",
    )

    assert utils._transcript_date_span("session") == MULTI_DAY_SPAN


def test_transcript_date_span_ignores_missing_file_and_garbage(transcript, monkeypatch):
    assert utils._transcript_date_span("session") is None
    transcript.write_bytes(b'garbage\n\xff\n{"message": {"timestamp": "2026-09-07T20:00:00Z"}}\n')
    assert utils._transcript_date_span("session") is None
    monkeypatch.setattr(utils, "find_transcript_jsonl", lambda session_id: None)
    assert utils._transcript_date_span("session") is None


def test_context_brief_displays_span_in_history_date_cell(session_note, tmp_vault):
    content = session_note.read_text(encoding="utf-8")
    session_note.write_text(
        content.replace("status: auto-logged\n", f'status: summarized\ndate_span: "{MULTI_DAY_SPAN}"\n')
        .split("## Summary\n", 1)[0] + SUMMARY,
        encoding="utf-8",
    )
    brief = utils.build_context_brief(str(tmp_vault), "claude-sessions", "claude-insights", "test-project")

    assert f"| 1 | 2026-09-07 (spans {MULTI_DAY_SPAN}) | 15m | {SUMMARY_TITLE} | develop |" in brief
