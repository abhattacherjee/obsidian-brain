import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/install-factory-digest.sh"
LABEL = "com.obsidian-brain.factory-digest"
DOMAIN = f"gui/{os.getuid()}"


@pytest.fixture
def env(tmp_path):
    stub = tmp_path / "launchctl"
    with os.fdopen(os.open(stub, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o755), "w") as f:
        f.write(
            '#!/bin/sh\n'
            'printf "%s\\0" "$@" >> "$CALL_LOG"\n'
            '[ "$1" != "$FAIL_COMMAND" ]\n'
        )
    return {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "LAUNCHCTL": str(stub),
        "CALL_LOG": str(tmp_path / "calls"),
        "FAIL_COMMAND": "",
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def run(env, *args):
    return subprocess.run(
        [SCRIPT, "--allow-worktree", *args], env=env, cwd=env["HOME"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )


def logged_args(env):
    return Path(env["CALL_LOG"]).read_bytes().decode().split("\0")[:-1]


def test_dry_run(tmp_path, env):
    python = tmp_path / "python & <test>"
    python.symlink_to(sys.executable)
    plist_dir = tmp_path / "agents"
    result = run(env, "--dry-run", "--python", python, "--plist-dir", plist_dir)
    assert result.returncode == 0, result.stderr
    log = str(tmp_path / "Library/Logs/obsidian-brain/factory-digest.log")
    assert plistlib.loads(result.stdout.encode()) == {
        "Label": LABEL,
        "ProgramArguments": [str(python), str(ROOT / "hooks/factory_digest.py"), "write"],
        "StartCalendarInterval": [{"Hour": 7, "Minute": 10}, {"Hour": 18, "Minute": 10}],
        "EnvironmentVariables": {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        "ProcessType": "Background",
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    assert not plist_dir.exists()
    assert not (tmp_path / "Library").exists()
    assert not Path(env["CALL_LOG"]).exists()


def test_install(tmp_path, env):
    plist_dir = tmp_path / "custom agents"
    plist = plist_dir / f"{LABEL}.plist"
    env["FAIL_COMMAND"] = "bootout"
    result = run(env, "--plist-dir", plist_dir)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"OK: installed {plist}"
    assert plistlib.loads(plist.read_bytes())["ProgramArguments"][0] == shutil.which(
        "python3", path=env["PATH"]
    )
    assert (tmp_path / "Library/Logs/obsidian-brain").is_dir()
    assert logged_args(env) == ["bootout", f"{DOMAIN}/{LABEL}", "bootstrap", DOMAIN, str(plist)]


def test_bootstrap_failure(env):
    env["FAIL_COMMAND"] = "bootstrap"
    result = run(env)
    assert result.returncode == 1
    assert "ERROR:" in result.stderr


def test_uninstall(tmp_path, env):
    plist = tmp_path / "Library/LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("old plist")
    env["FAIL_COMMAND"] = "bootout"
    for _ in range(2):
        result = run(env, "--uninstall")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"OK: removed {LABEL}"
        assert not plist.exists()
    assert logged_args(env) == ["bootout", f"{DOMAIN}/{LABEL}"] * 2


def test_uninstall_dry_run(tmp_path, env):
    plist_dir = tmp_path / "custom agents"
    plist_dir.mkdir()
    plist = plist_dir / f"{LABEL}.plist"
    plist.write_text("old plist")

    result = run(env, "--uninstall", "--dry-run", "--plist-dir", plist_dir)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"DRY RUN: would remove {plist} and boot out {LABEL}\n"
    assert plist.read_text() == "old plist"
    assert not Path(env["CALL_LOG"]).exists()


@pytest.mark.parametrize(("args", "error"), [
    (["--python", "python3"], "ERROR: --python must be an absolute path"),
    (["--python", "/dev/null"], "ERROR:"),
    (["--unknown"], "Usage:"),
])
def test_invalid_arguments(env, args, error):
    result = run(env, *args)
    assert result.returncode == 2
    assert error in result.stderr
    assert not Path(env["CALL_LOG"]).exists()


def test_worktree_refusal(tmp_path, env):
    main = tmp_path / "main"
    linked = tmp_path / "linked"
    main.mkdir()

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            cwd=main, env=env, stdin=subprocess.DEVNULL, check=True, capture_output=True,
        )

    git("init", "--template=")
    git("commit", "--allow-empty", "-m", "initial")
    git("worktree", "add", "--detach", linked)
    for checkout in (linked, main):
        script = checkout / "scripts" / SCRIPT.name
        script.parent.mkdir()
        shutil.copyfile(SCRIPT, script)
        result = subprocess.run(
            ["bash", script, "--dry-run"], env=env, cwd=tmp_path,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
        )
        if checkout == linked:
            assert result.returncode == 1
            assert result.stderr.strip() == f"ERROR: run from the main checkout, not a worktree ({linked.resolve()})"
        else:
            assert result.returncode == 0, result.stderr
            assert plistlib.loads(result.stdout.encode())["Label"] == LABEL
    assert not Path(env["CALL_LOG"]).exists()
