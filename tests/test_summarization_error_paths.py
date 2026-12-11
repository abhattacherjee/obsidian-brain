"""Exception boundaries for AI summary generation and upgrade workers."""
import re
import subprocess
from unittest.mock import Mock

import pytest

import obsidian_utils as utils
import open_item_dedup
import summarizer_metrics


SUMMARY = "## Summary\nUpdated the notes."
GENERATORS = ["generate_snapshot_summary", "generate_summary", "generate_summaries_batch"]


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(utils, "_summarizer_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(utils, "_summary_recovery_enabled", lambda: False)
    fake = Mock(return_value=subprocess.CompletedProcess([], 0, SUMMARY, ""))
    monkeypatch.setattr(utils.subprocess, "run", fake)
    return fake


def generate(name, tmp_path):
    metadata = {"vault_path": str(tmp_path), "sessions_folder": "sessions"}
    if name == "generate_summaries_batch":
        note = {"user_msgs": ["hi"], "assistant_msgs": ["hello"], "metadata": metadata}
        result, = utils.generate_summaries_batch([note], timeout=7, **metadata)
        return result
    return getattr(utils, name)(["hi"], ["hello"], metadata, timeout=7)


@pytest.mark.parametrize("name", GENERATORS)
@pytest.mark.parametrize("error", [OSError("E2BIG"), subprocess.CalledProcessError(1, "claude"),
                                   ValueError("invalid argument")])
def test_subprocess_error(name, error, tmp_path, run):
    run.side_effect = error
    assert generate(name, tmp_path) == (None, "haiku_subprocess_error")
    run.assert_called_once()


@pytest.mark.parametrize("name", GENERATORS)
def test_timeout_retries_once(name, tmp_path, run):
    run.side_effect = subprocess.TimeoutExpired("claude", 7)
    assert generate(name, tmp_path) == (None, "haiku_timeout")
    assert [call.kwargs["timeout"] for call in run.call_args_list] == [7, 14]


@pytest.mark.parametrize("name", GENERATORS)
@pytest.mark.parametrize("error", [KeyError, TypeError])
def test_subprocess_bug_propagates(name, error, tmp_path, run):
    run.side_effect = error("boom")
    with pytest.raises(error, match="boom"):
        generate(name, tmp_path)


@pytest.mark.parametrize("name", ["generate_summary", "generate_summaries_batch"])
@pytest.mark.parametrize("error", [ImportError, OSError])
def test_collection_error_keeps_summary(name, error, tmp_path, run, monkeypatch, capsys):
    if name == "generate_summaries_batch":
        run.return_value.stdout = "===== SUMMARY 1 =====\n" + SUMMARY
    monkeypatch.setattr(open_item_dedup, "collect_open_items", Mock(side_effect=error("unavailable")))
    assert generate(name, tmp_path) == (SUMMARY, None)
    assert "open item collection failed (non-fatal)" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["generate_summary", "generate_summaries_batch"])
def test_collection_bug_propagates(name, tmp_path, run, monkeypatch):
    monkeypatch.setattr(open_item_dedup, "collect_open_items", Mock(side_effect=KeyError("boom")))
    with pytest.raises(KeyError, match="boom"):
        generate(name, tmp_path)
    run.assert_not_called()


@pytest.fixture
def batch_output(run, monkeypatch):
    run.return_value.stdout = "===== SUMMARY 1 =====\n" + SUMMARY
    monkeypatch.setattr(open_item_dedup, "collect_open_items", lambda *a, **kw: [("a.md", 1, "task")])


@pytest.mark.parametrize("error", [ImportError, ValueError, re.error])
def test_batch_dedup_error_keeps_block(error, tmp_path, batch_output, monkeypatch, capsys):
    monkeypatch.setattr(utils, "_dedup_summary_open_items", Mock(side_effect=error("invalid item")))
    assert generate("generate_summaries_batch", tmp_path) == (SUMMARY, None)
    assert "dedup failed (non-fatal)" in capsys.readouterr().err


def test_batch_dedup_bug_propagates(tmp_path, batch_output, monkeypatch):
    monkeypatch.setattr(utils, "_dedup_summary_open_items", Mock(side_effect=KeyError("boom")))
    with pytest.raises(KeyError, match="boom"):
        generate("generate_summaries_batch", tmp_path)


@pytest.fixture
def normalize(batch_output, monkeypatch):
    monkeypatch.setattr(utils, "_summary_recovery_enabled", lambda: True)
    fake = Mock()
    monkeypatch.setattr(utils, "_normalize_summary", fake)
    return fake


@pytest.mark.parametrize("error", [ValueError, re.error])
def test_batch_parse_error_marks_missing_section(error, tmp_path, normalize):
    normalize.side_effect = error("bad heading")
    assert generate("generate_summaries_batch", tmp_path) == (None, "missing_section")


def test_batch_parse_bug_propagates(tmp_path, normalize):
    normalize.side_effect = KeyError("boom")
    with pytest.raises(KeyError, match="boom"):
        generate("generate_summaries_batch", tmp_path)


@pytest.mark.parametrize("size", [1, 3])
def test_upgrade_batch_isolates_generator_error(size, tmp_path, run, monkeypatch, capsys):
    paths = [str(tmp_path / f"{n}.md") for n in range(4)]
    prep = {"ok": True, "note_type": "claude-session", "user_msgs": ["hi"],
            "assistant_msgs": ["hello"], "metadata": {}, "source": "raw", "warnings": []}
    monkeypatch.setattr(utils, "_prepare_note_for_summary", lambda *args: prep)
    monkeypatch.setattr(summarizer_metrics, "append_metrics_record", lambda record: None)
    monkeypatch.setattr(utils, "upgrade_note_with_summary", lambda path, summary, *args, **kwargs: "Upgraded x")
    error = KeyError("x" * 600)
    solo = Mock(side_effect=error)
    batch = Mock(side_effect=[error, [(SUMMARY, None)]])
    monkeypatch.setattr(utils, "generate_summary", solo)
    monkeypatch.setattr(utils, "generate_summaries_batch", batch)

    results = utils.upgrade_batch(paths, str(tmp_path), "sessions", "project", summary_batch_size=size)
    assert [result["path"] for result in results] == paths
    affected = results
    if size == 3:
        affected = results[:3]
        assert results[3]["status"] == "Upgraded x"
        assert results[3]["fallback_reason"] is None
        solo.assert_not_called()
        assert batch.call_count == 2
        assert capsys.readouterr().err.count("Failed: KeyError") == 1
    else:
        assert solo.call_count == len(paths)
        batch.assert_not_called()
    for result in affected:
        assert result["status"] == f"Failed: KeyError: {str(error)[:500]}"
        assert result["elapsed_s"] == 0.0
        assert result["model_used"] is None
        assert result["fallback_reason"] == "worker_exception"
