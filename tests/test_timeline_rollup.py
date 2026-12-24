"""Day and week rollups (#548). No test here starts ``claude``."""

import fcntl
import itertools
import json
import re
import subprocess
import threading
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

import obsidian_utils
import timeline
import timeline_store
import vault_index
from obsidian_utils import RAW_SUMMARY_MARKER

TODAY = date(2026, 12, 1)
REAL_RUN_LLM = timeline._run_llm  # taken before any fixture replaces it


class Project:
    """A vault, its index and a fake model."""

    def __init__(self, tmp_path):
        self.vault = tmp_path / "vault"
        self.notes = self.vault / "claude-sessions"
        self.notes.mkdir(parents=True)
        self.db = str(tmp_path / "index.db")
        self.config = {
            "vault_path": str(self.vault), "timeline_enabled": True, "timeline_lines": 40,
            "timeline_max_calls": 8, "summary_model": "haiku", "summary_pipeline": "auto",
        }
        self.prompts = []
        self.reply = self.good_reply

    def session(self, day, name, summary="Shipped it."):
        path = self.notes / f"{name}.md"
        path.write_text(
            f"---\ntype: claude-session\nproject: demo\ndate: {day}\nstatus: summarized\n---\n"
            f"## Summary\n\n{summary}\n", encoding="utf-8")
        return path

    def run_llm(self, prompt, model, timeout):
        self.prompts.append(prompt)
        return self.reply(prompt)

    def good_reply(self, prompt):
        return json.dumps([
            {"period": label, "line": f"Line for {label}.", "cite": ids[:1]}
            for label, ids in entries(prompt).items()
        ]), None

    def build(self, **kwargs):
        self.prompts.clear()
        kwargs.setdefault("today", TODAY)
        return timeline.build_rollups(self.db, "demo", **kwargs)

    @property
    def rows(self):
        return timeline_store.load_rows(self.db, "demo")

    def view(self, today=TODAY):
        return timeline.render(self.db, "demo", today=today)

    def update(self, sql, *args):
        with closing(vault_index._connect(self.db)) as conn, conn:
            conn.execute(sql, args)


def entries(prompt):
    """Return {period label: [ids]} from a prompt."""
    blocks = re.split(r"^### Period ", prompt, flags=re.M)[1:]
    return {block.split(" ", 1)[0]: re.findall(r"^(s\d+) \|", block, re.M) for block in blocks}


@pytest.fixture
def empty(tmp_path, monkeypatch):
    made = Project(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(timeline, "load_config", lambda **kwargs: made.config)
    monkeypatch.setattr(timeline, "_run_llm", made.run_llm)
    monkeypatch.delenv(obsidian_utils.WORKER_ENV_VAR, raising=False)
    return made


def fill(project, weeks):
    """Give the project ``weeks`` old two-session weeks."""
    for week in range(weeks):
        monday = date(2026, 3, 2) + timedelta(weeks=week)
        project.session(monday, f"w{week}-a", f"Week {week} first.")
        project.session(monday + timedelta(days=2), f"w{week}-b", f"Week {week} second.")
    return project


@pytest.fixture
def days(empty):
    """Two two-session days and two single ones: the view needs two day rollups."""
    empty.config["timeline_lines"] = 4
    for number, day in enumerate(
        ["2026-11-24", "2026-11-24", "2026-11-26", "2026-11-26", "2026-11-28", "2026-11-30"]
    ):
        empty.session(day, f"s{number}", f"Session {number} done.")
    return empty


def labels(project, budget=None):
    tree = timeline.build_tree(timeline.load_leaves(project.db, "demo"))
    cover = timeline.fit_cover(tree, budget or project.config["timeline_lines"], TODAY)
    return [p.label for p in timeline.needed_periods(cover)]


def seed_ok_row(project):
    """Store one unrelated ok row, so the first-build exemption does not apply."""
    period = next(
        p for p in timeline._walk(timeline.build_tree(timeline.load_leaves(project.db, "demo")))
        if p.level == 2 and p.label not in labels(project)
    )
    timeline_store.save_rows(project.db, "demo", [
        timeline._row(period, status="ok", line="Seeded.", built_at="x")])


def sync(project):
    """Index every note again, even one rewritten within the file system's clock tick."""
    if Path(project.db).exists():
        project.update("UPDATE notes SET mtime = -1")
    vault_index.ensure_index(str(project.vault), ["claude-sessions"], db_path=project.db)


# --- building ---------------------------------------------------------------

def test_first_build_writes_the_needed_rollups_in_one_call(days):
    result = days.build()
    assert labels(days) == ["2026-11-24", "2026-11-26"]
    assert len(days.prompts) == result["calls"] == 1
    assert list(entries(days.prompts[0])) and set(entries(days.prompts[0])) == set(labels(days))
    assert (result["needed"], result["built"], result["failed"], result["pending"]) == (2, 2, 0, 0)
    assert result["waves"] == [1] and result["skipped_reason"] is None
    row = days.rows["2026-11-24"]
    assert row["status"] == "ok" and row["line"] == "Line for 2026-11-24."
    assert row["pending_since"] is None and row["model"] == "haiku"
    assert json.loads(row["children"]) == ["s0", "s1"]
    assert json.loads(row["cited"])[0] in {"s0", "s1"}
    view = days.view()
    assert "2 sessions — Line for 2026-11-24." in view and "pending" not in view
    assert result["bytes"] == len(view.encode("utf-8")) and result["lines"] == 4


def test_single_session_period_makes_no_call(empty):
    for day in range(1, 7):
        empty.session(f"2026-11-0{day}", f"s{day}")
    result = empty.build()
    assert empty.prompts == [] and result["needed"] == 0 and empty.rows == {}
    assert empty.view().count("[[s") == 6


def test_single_session_week_inside_a_shown_month_is_not_built(empty):
    fill(empty, 3)
    (empty.notes / "w1-b.md").unlink()
    for name in ("x", "y"):
        empty.session("2026-03-05", name)
    sync(empty)
    assert "2026-03" in labels(empty, 1)
    assert empty.build(budget=1)["built"] == 2
    assert set(empty.rows) == {"2026-W10", "2026-W12"}
    assert "2026-W11" not in empty.prompts[0]


def test_second_build_makes_no_call_and_logs_it(days, tmp_path):
    assert days.build()["calls"] == 1
    assert days.build()["calls"] == 0 and days.prompts == []
    log = (tmp_path / "home/.claude/obsidian-brain-hook.log").read_text().splitlines()
    assert [line.split()[1] for line in log] == ["Timeline", "Timeline"]
    names = [field.split("=")[0] for field in log[1].split()[2:]]
    assert names == [
        "project", "leaves", "lines", "needed", "built", "failed", "deferred", "pending",
        "calls", "waves", "reasons", "elapsed_s", "bytes",
    ]
    assert " calls=1 waves=1 " in log[0] and " calls=0 waves=- " in log[1]


def test_build_syncs_the_named_index_once(days, monkeypatch):
    seen, real = [], vault_index.ensure_index
    monkeypatch.setattr(vault_index, "ensure_index", lambda *a, **k: seen.append(k) or real(*a, **k))
    assert days.build()["built"] == 2  # the notes were on disk only
    assert seen == [{"db_path": days.db}]


def test_months_get_no_row_and_are_not_pending(empty):
    fill(empty, 9)
    result = empty.build(budget=2)
    levels = {period.level for period in timeline.needed_periods(timeline.fit_cover(
        timeline.build_tree(timeline.load_leaves(empty.db, "demo")), 2, TODAY))}
    assert levels >= {2, 3}
    assert result["built"] == 9 and {row["level"] for row in empty.rows.values()} == {2}
    view = timeline.render(empty.db, "demo", today=TODAY, budget=2)
    assert "rollup pending)" in view and "rollups pending._" not in view


def test_waiting_month_does_not_fire_the_batch_rule(days):
    for number in range(4):
        days.session(date(2026, 3, 2) + timedelta(weeks=number), f"m{number}a")
        days.session(date(2026, 3, 3) + timedelta(weeks=number), f"m{number}b")
    days.build(budget=6)
    assert any(label.count("-") == 1 and "W" not in label for label in labels(days, 6))
    days.session("2026-11-28", "late")
    for later in range(3):
        result = days.build(budget=6, today=TODAY + timedelta(days=later))
        assert (result["skipped_reason"], days.prompts) == ("batch_wait", [])
    assert all(row["level"] < 3 for row in days.rows.values())


# --- prompts and packing ----------------------------------------------------

def leaf(number, day=date(2026, 11, 2), text=None):
    text = "word " * 79 + "words" if text is None else text
    return timeline.Leaf(f"/n/leaf-{number:03d}.md", day, text, text)


@pytest.mark.parametrize(("count", "allowance"), [(1, 400), (100, 94), (141, 60), (142, 60)])
def test_block_stays_under_its_cap(count, allowance):
    assert len(leaf(0).text) == 400
    leaves = tuple(leaf(n, date(2026, 11, 2 + n * 6 // count)) for n in range(count))
    period = timeline.Period("2026-W45", 2, leaves[0].day, leaves[-1].day, (), leaves, "f")
    block, ids = timeline._block(period, 1000)
    header, *lines = block.splitlines()
    assert len(block) <= 12_000
    assert len(lines) == len(ids) == min(count, 141)
    texts = [line.split(" | ", 2)[2] for line in lines]
    assert allowance - 6 <= max(map(len, texts)) <= allowance
    if count == 142:
        assert header == "### Period 2026-W45 (141 of 142 entries)"
        assert "leaf-000" not in ids.values() and "leaf-141" in ids.values()
    else:
        assert header == f"### Period 2026-W45 ({count} entries)"


def test_packing_is_by_size_not_date():
    sizes = {"P1": 7000, "P2": 10000, "P3": 4000, "P4": 10000, "P5": 10000, "P6": 7000}
    items = [(label, size, date(2026, 1, n)) for n, (label, size) in enumerate(sizes.items(), 1)]
    calls = timeline.pack(items)
    assert [set(call) for call in calls] == [{"P5", "P1", "P6"}, {"P2", "P4", "P3"}]


def test_packing_puts_the_call_with_the_newest_period_first():
    items = [("a", 20000, date(2026, 1, 1)), ("b", 19000, date(2026, 1, 2)),
             ("c", 1000, date(2026, 1, 9))]
    assert timeline.pack(items) == [["a", "c"], ["b"]]


def test_packing_keeps_both_caps():
    small = timeline.pack((f"p{n:02d}", 10, TODAY) for n in range(13))
    assert sorted(map(len, small)) == [1, 12]
    large = timeline.pack((f"p{n}", 6000, TODAY) for n in range(5))
    assert sorted(map(len, large)) == [1, 4]


def test_real_calls_stay_under_the_caps(empty):
    for week in range(14):
        for number in range(12):
            empty.session(date(2026, 3, 2) + timedelta(weeks=week), f"w{week:02d}-{number:02d}",
                          "word " * 47 + "end.")
    empty.config["timeline_lines"] = 14
    result = empty.build()
    assert result["built"] == 14 and result["calls"] == len(empty.prompts) >= 2
    for prompt in empty.prompts:
        assert len(entries(prompt)) <= 12
        assert len(prompt) - len(timeline.PROMPT) <= 24_000
        ids = [i for group in entries(prompt).values() for i in group]
        assert len(ids) == len(set(ids))


def test_placeholders_are_counted_but_not_sent(days):
    days.session("2026-11-24", "raw", f"Session in demo. {RAW_SUMMARY_MARKER}")
    days.build()
    assert "### Period 2026-11-24 (2 entries, 1 not summarized yet)" in days.prompts[0]
    assert RAW_SUMMARY_MARKER not in days.prompts[0]
    assert days.rows["2026-11-24"]["leaf_count"] == 3


def test_entry_text_is_scrubbed_before_it_is_sent(days):
    token = "ghp_" + "a1B2" * 9
    days.session("2026-11-24", "s0", f"Rotated {token} yesterday.")
    days.build()
    assert token not in days.prompts[0]
    assert re.search(r"Rotated \S*REDACTED\S* yesterday\.", days.prompts[0])


def test_a_token_split_by_the_body_cut_leaves_no_fragment(days):
    token, cut = "ghp_" + "a1B2" * 9, vault_index.TIMELINE_BODY_CHARS

    def body_of(padding):
        days.session("2026-11-24", "s0", "Rotated the key" + " " * padding + token + " after.")
        sync(days)
        with closing(vault_index._connect(days.db)) as conn:
            return conn.execute("SELECT body FROM notes WHERE path LIKE '%/s0.md'").fetchone()[0]

    padding = cut - 14 - body_of(1).index(token) + 1  # 14 token characters before the cut
    body = body_of(padding)
    assert body[:cut].endswith(token[:14]) and len(body) > cut
    (leaf_,) = [x for x in timeline.load_leaves(days.db, "demo") if x.basename == "s0"]
    assert token[:4] not in leaf_.text + leaf_.summary
    assert leaf_.text == "Rotated the key"


def padded_leaf(days, before, after, at, position):
    """Index s0 with ``after`` padded so that ``after[at]`` is body character ``position``."""
    def body_of(padding):
        days.session("2026-11-24", "s0").write_text(
            "---\ntype: claude-session\nproject: demo\ndate: 2026-11-24\nstatus: summarized\n---\n"
            f"## Summary\n\n{before}{' ' * padding}{after}", encoding="utf-8")
        sync(days)
        with closing(vault_index._connect(days.db)) as conn:
            return conn.execute("SELECT body FROM notes WHERE path LIKE '%/s0.md'").fetchone()[0]

    body = body_of(position - body_of(1).index(after) - at + 1)
    assert body[position] == after[at]
    (found,) = [x for x in timeline.load_leaves(days.db, "demo") if x.basename == "s0"]
    return body, found


def test_a_whole_body_of_the_limit_keeps_its_last_word(days):
    after = "was cancelled."
    body, found = padded_leaf(
        days, "The release", after, len(after) - 1, vault_index.TIMELINE_BODY_CHARS - 1)
    assert len(body) == vault_index.TIMELINE_BODY_CHARS
    assert found.summary == "The release was cancelled."


@pytest.mark.parametrize("offset", [-1, 0], ids=["space-last-kept", "space-first-cut"])
def test_a_cut_between_words_keeps_the_word_before_it(days, offset):
    # The space between the words is the last kept character, or the first cut off.
    after = "done later"
    body, found = padded_leaf(
        days, "keep", after, after.index(" "), vault_index.TIMELINE_BODY_CHARS + offset)
    if offset == 0:
        assert body[vault_index.TIMELINE_BODY_CHARS - 1] == "e"
    assert len(body) > vault_index.TIMELINE_BODY_CHARS
    assert found.summary == "keep done"


def test_all_empty_period_gets_no_call_and_no_row(days):
    for name in ("s0", "s1"):
        days.session("2026-11-24", name, RAW_SUMMARY_MARKER)
    result = days.build()
    assert result["needed"] == 1
    assert "2026-11-24" not in days.prompts[0] and "2026-11-24" not in days.rows
    assert "2 sessions — not summarized yet" in days.view()


# --- replies ----------------------------------------------------------------

def reply_with(project, line="Fine.", cite=(), label="2026-11-24", extra=()):
    """Answer one period as given and every other one well."""
    def reply(prompt):
        found = json.loads(project.good_reply(prompt)[0])
        for item in found:
            if item["period"] == label:
                item.update(line=line, cite=cite(entries(prompt)) if callable(cite) else list(cite))
        return json.dumps(found + list(extra)), None
    project.reply = reply


def test_fenced_reply_is_read(days):
    days.reply = lambda prompt: (f"```json\n{days.good_reply(prompt)[0]}\n```", None)
    assert days.build()["built"] == 2


def test_unknown_period_is_dropped_and_good_ones_kept(days):
    reply_with(days, extra=[{"period": "2026-W01", "line": "Not asked for.", "cite": ["s1"]}, "text", None,
                            {"period": ["x"], "line": "Unhashable."}])
    assert days.build()["built"] == 2
    assert set(days.rows) == {"2026-11-24", "2026-11-26"}


def test_only_the_periods_own_ids_are_cited(days):
    def cite(ids):
        return ["s99", 7, *ids["2026-11-26"], *ids["2026-11-24"]]
    reply_with(days, cite=cite)
    days.build()
    assert json.loads(days.rows["2026-11-24"]["cited"]) == ["s0", "s1"]


def test_at_most_two_distinct_cites(days):
    days.session("2026-11-24", "third")
    reply_with(days, cite=lambda ids: [ids["2026-11-24"][0], *ids["2026-11-24"]])
    days.build()
    cited = json.loads(days.rows["2026-11-24"]["cited"])
    assert len(cited) == len(set(cited)) == 2


ISSUE_AT_CUT = "a" * 100 + " " + "b" * 76 + " #329 tail"


@pytest.mark.parametrize(("line", "stored"), [
    ("word " * 34, ("word " * 34).strip()),
    ("word " * 40, ("word " * 36).strip() + "…"),
    (ISSUE_AT_CUT, "a" * 100 + " " + "b" * 76 + "…"),
    ("Kept [[evil]] and [text](http://x.y) here", "Kept and text here"),
    ("Two\nlines\tand\x00 a \u202ebidi mark", "Two lines and a bidi mark"),
    ("Odd [[a [[b]] brackets", "Odd a brackets"),
    ("See [w](http://x.y/A_(b)) now", "See w now"),
    ("See [a [1] b](http://x.y) now", "See a [1] b now"),
    ("See [![a](http://x.y/i.png)](http://x.y) now", "See a now"),
    ("See ![a](http://x.y/i_(1).png) now", "See a now"),
])
def test_line_cleaning(days, line, stored):
    reply_with(days, line=line)
    days.build()
    got = days.rows["2026-11-24"]["line"]
    assert got == stored and len(got) <= 180 and "http" not in got and "](" not in got


@pytest.mark.parametrize("line", [
    "See ![x](http://h/a_(b_(c)).png) now",
    "[a [b [c]]](http://h)",
    "Joined ][[(http://h) by a removal",
    "Joined ghp_" + "a1B2" * 9 + "(http://h) by scrubbing",
], ids=["deep-url", "deep-text", "after-brackets", "after-scrub"])
def test_line_keeps_no_markdown_link(days, line):
    reply_with(days, line=line)
    days.build()
    got = days.rows["2026-11-24"]["line"]
    assert got and "](" not in got


@pytest.mark.parametrize("line", ["[" * 2000, "[(" * 1000, "[a](" * 500],
                         ids=["open", "bracket-paren", "open-link"])
def test_line_cleaning_stays_fast(line):
    assert len(line) == 2000
    begun = time.perf_counter()
    timeline._clean_line(line)
    assert time.perf_counter() - begun < 1


def test_only_a_line_over_2000_characters_is_unusable():
    assert timeline._clean_line("word " * 400).startswith("word word")
    assert timeline._clean_line("word " * 400 + "x") == ""


def test_line_is_scrubbed_before_it_is_cut(days):
    token = "ghp_" + "a1B2" * 9
    head = "a" * 150  # the token starts before character 180 and ends after it
    reply_with(days, line=f"{head} {token} tail")
    days.build()
    line = days.rows["2026-11-24"]["line"]
    assert token[:8] not in line
    assert line.startswith(f"{head} ") and "REDACTED" in line and line.endswith(" tail")


def test_line_is_scrubbed(days):
    token = "ghp_" + "a1B2" * 9
    reply_with(days, line=f"Used {token} today")
    days.build()
    line = days.rows["2026-11-24"]["line"]
    assert token not in line and line.startswith("Used ") and line.endswith(" today")


@pytest.mark.parametrize("line", [None, "", "   ", 7, ["x"], "[[only-a-link]]", "x" * 300])
def test_bad_line_fails_only_its_period(days, line):
    reply_with(days, line=line)
    result = days.build()
    assert (result["built"], result["failed"], result["reasons"]) == (1, 1, {"bad_line": 1})
    assert days.rows["2026-11-24"]["fail_reason"] == "bad_line"
    assert days.rows["2026-11-26"]["status"] == "ok"


def test_missing_period_fails_only_its_period(days):
    days.reply = lambda prompt: (json.dumps([{"period": "2026-11-26", "line": "Fine."}]), None)
    assert days.build()["reasons"] == {"missing_period": 1}
    assert days.rows["2026-11-26"]["status"] == "ok"


@pytest.mark.parametrize("raw", ["null", "false", "{}", '"text"', "not json", "[" * 100_000],
                         ids=["null", "false", "object", "string", "prose", "deep"])
def test_unusable_reply_fails_every_period(days, raw):
    days.reply = lambda prompt: (raw, None)
    result = days.build()
    assert (result["built"], result["reasons"]) == (0, {"parse_error": 2})


# --- the spawn --------------------------------------------------------------

@pytest.mark.parametrize(("outcome", "reason"), [
    (FileNotFoundError("claude"), "haiku_subprocess_error"),
    (PermissionError("claude"), "haiku_subprocess_error"),
    (subprocess.TimeoutExpired("claude", 90), "haiku_timeout"),
    (subprocess.CompletedProcess([], 1, "partial", "boom"), "haiku_subprocess_error"),
    (subprocess.CompletedProcess([], 0, " \n", ""), "empty_output"),
])
def test_model_unavailable_leaves_fallback_lines(days, monkeypatch, outcome, reason):
    monkeypatch.setattr(timeline, "_run_llm", REAL_RUN_LLM)
    monkeypatch.setattr(obsidian_utils, "_SECURE_DIR", str(days.vault.parent / "secure"))
    starts = []

    def run(argv, **kwargs):
        starts.append((argv, kwargs))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(timeline.subprocess, "run", run)
    result = days.build()
    assert (result["failed"], result["reasons"]) == (2, {reason: 2})
    assert len(starts) == 1  # no retry
    argv, kwargs = starts[0]
    assert argv == obsidian_utils.summarizer_argv("haiku") and kwargs["timeout"] == 90
    assert kwargs["env"][obsidian_utils.WORKER_ENV_VAR] == "1"
    assert kwargs["cwd"] == str(days.vault.parent / "secure/capture/worker-cwd")
    assert "### Period 2026-11-24" in kwargs["input"]
    view = days.view()
    assert view.count("rollup pending)") == 2 and "_2 rollups pending._" in view


def test_spawn_returns_the_reply(monkeypatch):
    monkeypatch.setattr(timeline.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess([], 0, "[]", ""))
    assert timeline._run_llm("p", "haiku", 90) == ("[]", None)


# --- attempts ---------------------------------------------------------------

def test_attempts_are_capped_until_the_input_changes(days):
    days.reply = lambda prompt: (None, "haiku_timeout")
    assert [days.build()["calls"] for _ in range(4)] == [1, 1, 1, 0]
    assert days.prompts == []
    assert {row["attempts"] for row in days.rows.values()} == {3}
    assert "rollups pending._" not in days.view() and "rollup pending)" in days.view()
    status = timeline.status(days.db, "demo").splitlines()
    assert "failed: 2" in status and "pending: 0" in status
    assert {row["pending_since"] for row in days.rows.values()} == {None}

    days.session("2026-11-24", "s0", "A new summary.")
    assert days.build()["calls"] == 1 and set(entries(days.prompts[0])) == {"2026-11-24"}
    assert days.rows["2026-11-24"]["attempts"] == 1


def test_changed_given_up_period_waits_on_a_new_clock(days):
    days.reply = lambda prompt: (None, "haiku_timeout")
    for _ in range(3):
        days.build()
    sync(days)
    seed_ok_row(days)
    days.session("2026-11-24", "s0", "A new summary.")
    result = days.build(today=TODAY + timedelta(days=10))
    assert (result["skipped_reason"], result["pending"]) == ("batch_wait", 1)
    assert days.rows["2026-11-24"]["pending_since"] == "2026-12-11"


def test_prompt_version_and_forget_reopen_a_given_up_period(days, monkeypatch):
    days.reply = lambda prompt: (None, "haiku_timeout")
    for _ in range(3):
        result = days.build()
    assert result["pending"] == 0
    assert timeline.forget(days.db, "demo", "2026-11-24") == 1
    assert days.build()["calls"] == 1 and set(entries(days.prompts[0])) == {"2026-11-24"}
    monkeypatch.setattr(timeline, "PROMPT_VERSION", "t2")
    days.build()
    assert set(entries(days.prompts[0])) == {"2026-11-24", "2026-11-26"}


# --- limits -----------------------------------------------------------------

def five_calls(project):
    """Ten weeks of about 11,000 prompt characters each pack two to a call."""
    for week in range(10):
        for number in range(48):
            project.session(date(2026, 3, 2) + timedelta(weeks=week), f"w{week}-{number:02d}",
                            "word " * 47 + "end.")
    project.config["timeline_lines"] = 10


def test_max_calls_defers_the_oldest(empty):
    five_calls(empty)
    result = empty.build(max_calls=3)
    assert len(empty.prompts) == result["calls"] == 3
    assert result["deferred"] == {"max_calls": 4} and result["pending"] == 4
    waiting = {label for label, row in empty.rows.items() if row["status"] == "pending"}
    assert len(waiting) == 4 and min(empty.rows) in waiting
    assert all(empty.rows[label]["pending_since"] == "2026-12-01" for label in waiting)
    empty.config["timeline_max_calls"] = 1  # two calls are still needed
    result = empty.build(today=TODAY + timedelta(days=3))
    assert result["calls"] == 1 and result["deferred"] == {"max_calls": 2}


def test_deadline_defers_calls_that_have_not_started(days, monkeypatch):
    clock = iter([0.0] + [151.0] * 9)
    monkeypatch.setattr(timeline.time, "monotonic", lambda: next(clock))
    result = days.build()
    assert days.prompts == [] and result["calls"] == 0 and result["waves"] == []
    assert result["deferred"] == {"deadline": 2} and result["pending"] == 2


def test_a_call_starts_at_the_deadline(days, monkeypatch):
    clock = itertools.chain([0.0], itertools.repeat(150.0))
    monkeypatch.setattr(timeline.time, "monotonic", lambda: next(clock))
    assert days.build()["calls"] == 1 and len(days.prompts) == 1


def test_deadline_stops_a_queued_call(days, monkeypatch):
    monkeypatch.setattr(timeline, "CALL_PERIODS", 1)
    monkeypatch.setattr(timeline, "PARALLEL_CALLS", 1)
    now = [0.0]
    monkeypatch.setattr(timeline.time, "monotonic", lambda: now[0])
    good = days.reply

    def slow(prompt):
        now[0] = 151.0
        return good(prompt)

    days.reply = slow
    result = days.build()
    assert len(days.prompts) == result["calls"] == result["built"] == 1
    assert result["deferred"] == {"deadline": 1} and result["pending"] == 1


def test_calls_run_in_parallel(days, monkeypatch):
    monkeypatch.setattr(timeline, "CALL_PERIODS", 1)
    both, good = threading.Barrier(2), days.reply

    def meet(prompt):
        both.wait(timeout=5)  # breaks unless the other call is running too
        return good(prompt)

    days.reply = meet
    assert days.build()["built"] == 2


def test_each_reply_is_saved_as_it_lands(days, monkeypatch):
    monkeypatch.setattr(timeline, "CALL_PERIODS", 1)
    good = days.reply

    def second_waits(prompt):
        if "2026-11-26" in entries(prompt):
            limit = time.monotonic() + 5
            with closing(vault_index._connect(days.db)) as conn:
                while not conn.execute(
                    "SELECT 1 FROM timeline_rollups WHERE period = '2026-11-24' AND status = 'ok'"
                ).fetchone():
                    assert time.monotonic() < limit, "the first reply was not saved"
                    time.sleep(0.01)
        return good(prompt)

    days.reply = second_waits
    assert days.build()["built"] == 2


def test_a_failed_save_loses_only_its_own_call(days, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(timeline, "CALL_PERIODS", 1)
    real, good, tried = timeline_store.save_rows, days.reply, threading.Event()

    def save(db_path, project_key, rows):
        if rows[0]["period"] == "2026-11-24":
            tried.set()
            raise vault_index.sqlite3.OperationalError("database is locked")
        real(db_path, project_key, rows)

    def good_one_lands_last(prompt):
        if "2026-11-26" in entries(prompt):
            assert tried.wait(5)
        return good(prompt)

    monkeypatch.setattr(timeline_store, "save_rows", save)
    days.reply = good_one_lands_last
    result = days.build()
    assert (result["calls"], result["built"], result["failed"], result["pending"]) == (2, 1, 1, 1)
    assert result["reasons"] == {"save_error": 1} and result["deferred"] == {}
    assert days.rows["2026-11-26"]["status"] == "ok"
    lost = days.rows["2026-11-24"]
    assert (lost["status"], lost["attempts"], lost["pending_since"]) == ("pending", 0, "2026-12-01")
    assert "not saved: database is locked" in capsys.readouterr().err
    log = (tmp_path / "home/.claude/obsidian-brain-hook.log").read_text()
    assert " built=1 failed=1 deferred=0 " in log and " reasons=save_error:1 " in log


def test_a_failed_save_counts_every_period_of_its_call(days, monkeypatch):
    def save(*args):
        raise vault_index.sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(timeline_store, "save_rows", save)
    result = days.build()
    assert (result["calls"], result["built"], result["failed"], result["pending"]) == (1, 0, 2, 2)
    assert result["reasons"] == {"save_error": 2} and result["deferred"] == {}


@pytest.mark.parametrize("where", ["call", "reply"])
def test_an_unexpected_error_keeps_the_later_replies(days, monkeypatch, where):
    monkeypatch.setattr(timeline, "CALL_PERIODS", 1)
    failed, good, real = threading.Event(), days.reply, timeline._reply_rows

    class Pool(timeline.ThreadPoolExecutor):
        def submit(self, fn, *args):
            future = super().submit(fn, *args)
            real_result = future.result

            def result(timeout=None):
                try:
                    return real_result(timeout)
                except RuntimeError:
                    failed.set()  # the build has now taken the failure
                    raise

            future.result = result
            return future

    def reply(prompt):
        if "2026-11-26" in entries(prompt):
            if where == "call":
                raise RuntimeError("boom")
        else:
            assert failed.wait(5)
        return good(prompt)

    def reply_rows(periods, *args):
        if where == "reply" and periods[0].label == "2026-11-26":
            failed.set()
            raise RuntimeError("boom")
        return real(periods, *args)

    monkeypatch.setattr(timeline, "ThreadPoolExecutor", Pool)
    monkeypatch.setattr(timeline, "_reply_rows", reply_rows)
    days.reply = reply
    with pytest.raises(RuntimeError, match="boom"):
        days.build()
    assert days.rows["2026-11-24"]["status"] == "ok"
    assert days.rows["2026-11-26"]["status"] == "pending"


@pytest.mark.parametrize(("case", "fields"), [
    ("batch_wait", (" deferred=0 ", " reasons=batch_wait:2 ")),
    ("max_calls", (" deferred=2 ", " reasons=max_calls:2 ")),
])
def test_log_line_says_why_work_was_left(days, monkeypatch, tmp_path, case, fields):
    if case == "batch_wait":
        days.build()
        days.session("2026-11-24", "late")
        days.session("2026-11-26", "later")
        days.build()
    else:
        monkeypatch.setattr(timeline, "CALL_PERIODS", 1)
        days.session("2026-11-28", "s6")  # a third pending day
        days.build(max_calls=1)
    line = (tmp_path / "home/.claude/obsidian-brain-hook.log").read_text().splitlines()[-1]
    assert all(field in line for field in fields), line


# --- batching ---------------------------------------------------------------

@pytest.fixture
def one_pending(days):
    """One pending day, and one ok row so that this is not a first build."""
    for name in ("s2", "s3"):
        (days.notes / f"{name}.md").unlink()
    days.session("2026-11-25", "s2")
    days.session("2026-11-26", "s3")
    days.config["timeline_lines"] = 5
    sync(days)
    seed_ok_row(days)
    assert labels(days) == ["2026-11-24"]
    return days


def test_small_batch_waits_and_the_clock_starts_once(one_pending):
    first = one_pending.build(today=TODAY)
    second = one_pending.build(today=TODAY + timedelta(days=2))
    for result in (first, second):
        assert result["skipped_reason"] == "batch_wait"
        assert (result["calls"], result["pending"]) == (0, 1)
    assert one_pending.rows["2026-11-24"]["pending_since"] == "2026-12-01"
    assert "rollup pending)" in one_pending.view()
    third = one_pending.build(today=TODAY + timedelta(days=3))
    assert third["calls"] == 1
    assert one_pending.rows["2026-11-24"]["pending_since"] is None


def test_failed_row_below_the_cap_keeps_its_clock(one_pending):
    good = one_pending.reply
    one_pending.reply = lambda prompt: (None, "haiku_timeout")
    one_pending.build(force=True)
    row = one_pending.rows["2026-11-24"]
    assert (row["status"], row["attempts"], row["pending_since"]) == ("failed", 1, "2026-12-01")
    one_pending.reply = good
    assert one_pending.build(today=TODAY + timedelta(days=3))["built"] == 1


def test_two_wait_and_three_build(days):
    sync(days)
    seed_ok_row(days)
    assert days.build()["skipped_reason"] == "batch_wait"
    assert days.rows["2026-11-26"]["status"] == "pending"
    days.session("2026-11-28", "s6")
    result = days.build()
    assert result["needed"] == 3 and result["calls"] == 1


def test_cleared_clock_does_not_carry_over(days):
    days.build()
    days.session("2026-11-24", "late")
    result = days.build(today=TODAY + timedelta(days=1))
    assert result["skipped_reason"] == "batch_wait"
    assert days.rows["2026-11-24"]["pending_since"] == "2026-12-02"


def test_stale_line_is_kept_while_waiting(days):
    days.build()
    late = days.session("2026-11-24", "late")
    days.build()
    assert "Line for 2026-11-24. (stale)" in days.view()
    late.unlink()  # the old input is back, so the row is fresh and the clock stops
    assert days.build()["needed"] == 0
    assert days.rows["2026-11-24"]["pending_since"] is None


def test_force_skips_the_wait(one_pending):
    assert one_pending.build()["calls"] == 0
    assert one_pending.build(force=True)["calls"] == 1


def test_first_build_never_waits(one_pending):
    one_pending.update("DELETE FROM timeline_rollups")
    result = one_pending.build()
    assert (result["needed"], result["calls"]) == (1, 1)


# --- cleanup and forget -----------------------------------------------------

def test_rows_of_vanished_periods_go(days):
    days.build()
    (days.notes / "s2.md").unlink()
    (days.notes / "s3.md").unlink()
    days.session("2026-11-29", "s6")
    days.session("2026-11-29", "s7")
    days.build()
    assert set(days.rows) == {"2026-11-24", "2026-11-29"}


def test_waiting_row_of_an_unneeded_period_goes(one_pending):
    one_pending.build()
    assert one_pending.rows["2026-11-24"]["status"] == "pending"
    one_pending.build(budget=3)
    assert "2026-11-24" not in one_pending.rows


def test_forget_takes_the_ancestors_and_nothing_else(days):
    days.build()
    # 2026-09-28 is in the week whose Thursday is 1 October.
    mine = ["2026-09-28", "2026-W40", "2026-10", "2026-Q4"]
    timeline_store.save_rows(days.db, "demo", [
        {**timeline._row(timeline.Period(label, 1, TODAY, TODAY, (), (), "f")), "status": "ok"}
        for label in [*mine, "2026-09", "2026-Q3"]
    ])
    assert timeline.forget(days.db, "Demo", "2026-W40") == 3
    assert {"2026-09-28", "2026-09", "2026-Q3", "2026-11-24"} <= set(days.rows)
    assert timeline.forget(days.db, "demo", "2026-09-28") == 1
    assert timeline.forget(days.db, "demo", "2026-09-28") == 0


def test_forget_on_a_day_takes_all_four_levels(days):
    mine = ["2026-09-28", "2026-W40", "2026-10", "2026-Q4"]
    others = {"2026-09-29", "2026-W41", "2026-09", "2026-Q3"}
    sync(days)
    timeline_store.save_rows(days.db, "demo", [
        {**timeline._row(timeline.Period(label, 1, TODAY, TODAY, (), (), "f")), "status": "ok"}
        for label in [*mine, *others]
    ])
    assert timeline.forget(days.db, "demo", "2026-09-28") == 4
    assert set(days.rows) == others


def test_forget_does_not_create_or_sync_an_index(tmp_path, monkeypatch):
    monkeypatch.setattr(vault_index, "ensure_index", lambda *a, **k: pytest.fail("synced"))
    assert timeline.forget(str(tmp_path / "none.db"), "demo", "2026-W40") == 0
    assert not (tmp_path / "none.db").exists()


@pytest.mark.parametrize(("label", "level", "first"), [
    ("2026-11-28", 1, "2026-11-28"), ("2026-W53", 2, "2026-12-28"),
    ("2026-11", 3, "2026-11-02"), ("2026-Q4", 4, "2026-09-28"),
])
def test_parse_period(label, level, first):
    assert timeline.parse_period(label) == (level, date.fromisoformat(first))


@pytest.mark.parametrize("label", [
    "../../x", "2026-13", "2026-00", "2027-W53", "2026-W00", "2026-02-30", "2026-Q5", "2026",
    "2026-11\n", "２０２６-11", "0000-Q1", "9999-12-31x", "",
])
def test_parse_period_rejects(label):
    with pytest.raises(ValueError):
        timeline.parse_period(label)


# --- skips and the lock -----------------------------------------------------

def test_disabled_and_subagent_builds_do_nothing(days, monkeypatch):
    days.config["summary_pipeline"] = "subagent"
    assert days.build()["skipped_reason"] == "subagent_pipeline"
    days.config["timeline_enabled"] = False
    assert days.build()["skipped_reason"] == "disabled"
    assert days.prompts == [] and not Path(days.db).exists()


@pytest.mark.parametrize("value", ["false", "true", 1, None])
def test_only_a_real_true_enables_the_timeline(days, monkeypatch, value):
    days.build()
    assert days.view()

    def unexpected(*_args, **_kwargs):
        pytest.fail("the index was used")

    for name in ("ensure_index", "connect_read_only", "_connect"):
        monkeypatch.setattr(vault_index, name, unexpected)
    days.config["timeline_enabled"] = value
    assert days.build()["skipped_reason"] == "disabled"
    assert timeline.show(days.db, "demo", today=TODAY) == "" == days.view()


def test_worker_build_does_nothing(days, monkeypatch):
    monkeypatch.setenv(obsidian_utils.WORKER_ENV_VAR, "1")
    assert days.build()["skipped_reason"] == "worker"
    assert days.prompts == []


def test_fewer_than_six_sessions(days):
    (days.notes / "s0.md").unlink()
    assert days.build()["skipped_reason"] == "few_sessions"
    assert days.prompts == []


@pytest.mark.parametrize("vault", ["", "missing"])
def test_missing_vault_folder_keeps_the_index(days, vault):
    days.build()
    days.config["vault_path"] = vault and str(days.vault / vault)
    with pytest.raises(ValueError, match="vault folder not found"):
        days.build()
    assert len(timeline.load_leaves(days.db, "demo")) == 6


@pytest.mark.parametrize("key", ["timeline_lines", "timeline_max_calls"])
@pytest.mark.parametrize("value", [0, "8", True, None])
def test_bad_limits_raise(days, key, value):
    days.config[key] = value
    with pytest.raises(ValueError, match="positive integer"):
        days.build()
    assert days.prompts == []


def test_running_build_holds_the_lock_but_no_transaction(days):
    started, release = threading.Event(), threading.Event()
    good = days.reply

    def slow(prompt):
        started.set()
        assert release.wait(10)
        return good(prompt)

    days.reply = slow
    results = []
    thread = threading.Thread(target=lambda: results.append(days.build()))
    thread.start()
    try:
        assert started.wait(10)
        second = timeline.build_rollups(days.db, "DEMO", today=TODAY)
        assert (second["skipped_reason"], second["calls"]) == ("locked", 0)
        assert timeline.forget(days.db, "demo", "2026-11-24") is None
        assert days.rows["2026-11-24"]["status"] == "pending"
        begun = time.monotonic()
        days.update("UPDATE notes SET mtime = mtime")
        assert time.monotonic() - begun < 4  # below SQLite's 5 s lock wait
    finally:
        release.set()
        thread.join(10)
    assert results[0]["built"] == 2 and len(days.prompts) == 1
    assert timeline.forget(days.db, "demo", "2026-11-24") == 1


def test_lock_file_is_private(days):
    days.build()
    (lock,) = Path(obsidian_utils._SECURE_DIR).glob("timeline-*.lock")
    assert lock.stat().st_mode & 0o777 == 0o600
    assert "demo" not in lock.name
    with open(lock) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released after the build
