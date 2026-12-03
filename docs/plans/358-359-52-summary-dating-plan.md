# Plan: summaries match their note's date (#358, #359) and the summary path stops swallowing bugs (#52)

One branch, one PR, one commit per task. Milestone v3.13.

## Cause (checked on live data)

`upgrade_unsummarized_note` and `upgrade_batch` call `_prepare_note_for_summary`, which runs
`parse_full_transcript` over the whole session JSONL at upgrade time. `generate_snapshot_summary`
then samples the last 10 user and assistant messages. A snapshot upgraded days after it was taken
is summarised from the session's newest messages. Live case: snapshot
`2026-11-28-claude-code-skills-9765-snapshot-093442` (taken 16:34:42Z) describes the v4.4.0
release, whose first transcript mention is at 19:19:42Z. A session note is summarised from the
whole transcript too, so a multi-day session's summary covers days its `date:` does not (#358).

## Task 1: bound a snapshot's transcript by its capture time (#359)

Delegate: codex — self-contained: two hook files plus one new test file, with a pytest check.

- `parse_full_transcript(jsonl_path, max_bytes=5_000_000, until=None)`: when `until` (aware
  `datetime`) is set, scan the file line by line in binary, `json.loads` each line, and stop at the
  first record whose top-level `timestamp` parses (`_parse_ts`) to a time later than `until`. Its
  byte offset becomes the end of the readable range. Apply the existing head+tail byte budget to
  `[0, end)`, not to the whole file. Records with no timestamp before the cut stay.
- Return two new keys: `first_ts` and `last_ts`, ISO strings of the first and last parseable
  top-level timestamps among the kept records, or `None`.
- New `_snapshot_capture_time(raw_lines, note_path) -> datetime | None`: frontmatter `captured_at`
  (ISO, offset-aware) wins; else the file name `YYYY-MM-DD-…-snapshot-HHMMSS.md` read as local
  time and made aware with `.astimezone()`; else `None`.
- `_prepare_note_for_summary` and `prepare_summary_input`: for `type: claude-snapshot`, pass
  `until=_snapshot_capture_time(...)`. With no capture time, use the note's own
  `## Last messages (raw)` section and not the full transcript (label source
  `raw note (no capture time)`).
- `obsidian_context_snapshot.py`: write `captured_at: <now ISO with offset>` from the same `now`
  that gives `date_str` and `hhmmss`. Update `templates/snapshot.md` to match.
- Tests (new `tests/test_summary_dating.py`): multi-day JSONL fixture; two snapshots at different
  times get different prompts; a cut inside a file over `max_bytes` keeps pre-cut records only
  (the tail is the pre-cut tail, not the file tail); `captured_at` beats the file name; file-name
  fallback under `TZ=America/Denver`; no capture time uses the raw section; `prepare_summary_input`
  applies the cut.

## Task 2: provenance and span fields on upgrade (#358, #359)

Delegate: codex — same two-file surface plus tests; pytest check.

- `_prepare_note_for_summary` computes `date_span` for session notes (not snapshots): local dates
  (`astimezone()`) of `first_ts` and `last_ts`; when they differ, `"A to B"`; else `None`.
- `upgrade_note_with_summary(..., date_span=None)`: always adds `generated_at: <now ISO>` to the
  frontmatter (replacing an existing one). When `date_span` is set, adds `date_span: "A to B"` and
  puts one line right after the `## Summary` heading:
  `> Spans A to B. This summary covers the whole session, not only <date>.`
- Pass `date_span` from both the solo path (`upgrade_unsummarized_note`) and the batched path
  (`upgrade_batch` step 5).
- Tests: single-day note has neither field nor line; multi-day note has both; evening session in
  `TZ=America/Denver` whose UTC dates differ but local date does not gets no span; both paths
  write the field; `generated_at` present and replaced on a second upgrade; the post-write
  verification still passes.

## Task 3: narrow the summary-path catches (#52)

Delegate: codex — one source file plus one test file; pytest check names the functions.

- `generate_snapshot_summary`, `generate_summary`, `generate_summaries_batch`: replace each
  `except Exception` around `subprocess.run` with `except (OSError, subprocess.SubprocessError,
  ValueError)`. The open-item collection catch becomes `except (ImportError, OSError,
  sqlite3.Error, ValueError)`. The batch dedup catch and the batch parse catch become
  `except (ValueError, re.error)` (parse) and `except (OSError, ValueError)` (dedup).
- Outer firewall: in `upgrade_batch` step 5, wrap the `generate_summaries_batch` call so an
  unexpected exception becomes a per-note result `Failed: <Type>: <msg>` with
  `fallback_reason="worker_exception"` for each note of that group, and the other groups go on.
  The solo path already isolates per note.
- Tests (new `tests/test_summarization_error_paths.py`): for each narrowed site, the expected class
  still gives the old fallback reason, and a `KeyError`/`TypeError` propagates out of the function;
  through `upgrade_batch` (batch size 1 and 3) it becomes `Failed: KeyError…` for that note only.

## Task 4: skills disclose the span, docs (#358)

Delegate: claude — Markdown skill text plus CHANGELOG; no check command proves it.

- `skills/standup/SKILL.md`: when a matched note has `date_span`, the standup marks it
  `(spans A to B)` and does not present its work as the start day's.
- `skills/recall/SKILL.md`: the session-history row shows the span when the note has one.
- CHANGELOG `[Unreleased]` entries for #358, #359, #52. Architecture JSON: check whether a flow or
  type text names snapshot frontmatter fields; update if so.

## Failure modes

- **Fail-open paths:** a cut-off scan that hits an unreadable or unparsable line must not drop the
  cut and fall back to the whole file. Test: a garbage line before the cut, records after the cut
  still excluded. No capture time → raw section, never the full transcript (test).
- **Exit codes:** no CLI exit codes change. The upgrade statuses stay `Upgraded …` / `Failed: …`;
  tests assert both.
- **Date boundaries:** transcript timestamps are UTC `Z`; snapshot names are local. Tests run with
  `TZ=America/Denver` for the file-name fallback and for an evening session that crosses UTC
  midnight but not local midnight (no span).
- **Doc counts:** CHANGELOG and skill text state no counts; none to check.
- **Broken Markdown:** the span line sits inside `## Summary`; the post-write verification regex
  must still find the summary signature (test).
- **Unrelated changes:** the write-back index, theme and dedup catches in
  `upgrade_note_with_summary` stay as they are (approved scope).
- **Inputs:** reads the session JSONL (source of truth for times), the note frontmatter
  (`captured_at`, `date`, `type`) and the note file name. A JSONL missing → existing raw-note
  fallback (test exists). A note with neither `captured_at` nor a parsable name → raw section
  (test).

## Out of scope

Repairing notes already damaged; a retro mtime guard; the 2026-11-28 openclaw-body case (file
rewritten since; unreproduced hypothesis).
