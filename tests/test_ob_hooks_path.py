"""Compare the shared resolver with both inline skill entry points (#561)."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from test_hooks_resolver_drift import FORM_A, FORM_B


HELPER = Path(__file__).resolve().parents[1] / "hooks" / "ob_hooks_path.py"


def test_helper_def_is_byte_identical_to_form_a():
    pattern = rb"^def _ob_hooks\(\):\n.*?^    return max\([^\n]*\n"
    actual = re.search(pattern, HELPER.read_bytes(), re.MULTILINE | re.DOTALL)
    expected = re.search(pattern, FORM_A.encode(), re.MULTILINE | re.DOTALL)
    assert actual and expected
    assert actual.group() == expected.group()


def _python(args, home, cwd):
    return subprocess.run(
        [sys.executable, *args],
        cwd=cwd,
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _old_inline(form, home, cwd):
    code = form.replace("sys.path.insert(0, _ob_hooks())", "print(_ob_hooks())")
    return _python(["-c", code], home, cwd).strip()


def _new_script(home, cwd, helper=HELPER):
    return _python([str(helper)], home, cwd).strip()


def _new_runpy(home, cwd):
    code = 'import runpy, sys; print(runpy.run_path(sys.argv[1])["_ob_hooks"]())'
    return _python(["-c", code, str(HELPER)], home, cwd).strip()


def _cache(home, version):
    hooks = home / ".claude/plugins/cache/m/obsidian-brain" / version / "hooks"
    hooks.mkdir(parents=True)
    return hooks


def _registry(home, contents):
    path = home / ".claude/plugins/known_marketplaces.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")


def _checkout(home, cwd, location, source="directory", sentinel=True):
    hooks = cwd / location / "hooks"
    hooks.mkdir(parents=True)
    if sentinel:
        (hooks / "obsidian_utils.py").touch()
    entry = {"source": {"source": source}, "installLocation": str(location)}
    _registry(home, json.dumps({"m": entry}))
    return hooks


@pytest.mark.parametrize(
    "layout, versions, winner",
    [
        ("directory", (), "checkout"),
        ("missing-sentinel", ("3.1.0",), "3.1.0"),
        ("github", ("3.1.0",), "3.1.0"),
        ("relative", ("3.1.0",), "3.1.0"),
        ("cache-only", ("3.9.0", "3.10.0"), "3.10.0"),
        ("non-numeric", ("dev", "3.10.0-rc1"), "hooks"),
        ("empty", (), "hooks"),
        ("malformed", ("3.2.0",), "3.2.0"),
        ("list", ("3.2.0",), "3.2.0"),
        ("directory", ("9.9.9",), "checkout"),
    ],
)
def test_differential_layouts(tmp_path, layout, versions, winner):
    home = tmp_path / "home"
    home.mkdir()
    paths = {version: _cache(home, version) for version in versions}
    paths["hooks"] = "hooks"
    if layout in {"directory", "missing-sentinel", "github", "relative"}:
        location = "rel/path" if layout == "relative" else tmp_path / "checkout"
        paths["checkout"] = _checkout(
            home, tmp_path, location,
            source="github" if layout == "github" else "directory",
            sentinel=layout != "missing-sentinel",
        )
    elif layout == "malformed":
        _registry(home, "{not json")
    elif layout == "list":
        _registry(home, "[]")

    expected = str(paths[winner])
    assert _old_inline(FORM_A, home, tmp_path) == expected
    assert _old_inline(FORM_B, home, tmp_path) == expected
    assert _new_script(home, tmp_path) == expected
    assert _new_runpy(home, tmp_path) == expected


def test_bootstrap_dir_differs_from_resolved(tmp_path):
    home = tmp_path / "home"
    cached_hooks = _cache(home, "3.1.0")
    (cached_hooks / "obsidian_utils.py").touch()
    copy = cached_hooks / HELPER.name
    shutil.copyfile(HELPER, copy)
    checkout = _checkout(home, tmp_path, tmp_path / "checkout")
    output = _new_script(home, tmp_path, copy)
    assert output == _old_inline(FORM_A, home, tmp_path) == str(checkout)


def test_runpy_does_not_print(tmp_path):
    code = "import runpy, sys; runpy.run_path(sys.argv[1])"
    assert _python(["-c", code, str(HELPER)], tmp_path, tmp_path) == ""
