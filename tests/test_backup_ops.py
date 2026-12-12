"""Tests for the ops/ wrappers and installer of the restic backup (#356).

The wrappers own the failure notice (trap EXIT); hooks/vault_backup.py is replaced here by
a fake interpreter so each exit path can be forced. The notifier is a stub that logs its
argv. No test reaches restic, B2, Discord or the real launchd.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
OPS = REPO / "ops"

STUB_NOTIFY = textwrap.dedent("""
    import json, os, sys
    with open(os.environ["STUB_NOTICES"], "a") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ)}) + "\\n")
""")


@pytest.fixture
def ops_env(tmp_path):
    home = tmp_path / "backup-home"
    home.mkdir()
    notify = tmp_path / "notify.py"
    notify.write_text(STUB_NOTIFY)
    fake_py = tmp_path / "fake-python"
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ["PATH"],
        "OBSIDIAN_BRAIN_BACKUP_HOME": str(home),
        "OBSIDIAN_BRAIN_RESTIC_NOTIFY": str(notify),
        "OBSIDIAN_BRAIN_BACKUP_PYTHON": str(fake_py),
        "STUB_NOTICES": str(tmp_path / "notices.jsonl"),
        "FAKE_ARGS": str(tmp_path / "fake-args"),
    }
    return {"tmp": tmp_path, "home": home, "fake_py": fake_py, "env": env,
            "notify": notify, "notices": tmp_path / "notices.jsonl"}


def _fake_python(ops_env, body: str) -> None:
    ops_env["fake_py"].write_text(
        "#!/bin/bash\n"
        f'if [ "$1" = "$OBSIDIAN_BRAIN_RESTIC_NOTIFY" ]; then exec {shlex.quote(sys.executable)} "$@"; fi\n'
        'echo "$@" > "$FAKE_ARGS"\n' + body
    )
    ops_env["fake_py"].chmod(0o755)


def _notices(ops_env) -> list:
    path = ops_env["notices"]
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def _run(ops_env, script: str, **extra) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/bash", str(OPS / script)], env={**ops_env["env"], **extra},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("script,job,noun", [
    ("backup-obsidian-brain.sh", "backup", None),
    ("restore-drill-obsidian-brain.sh", "drill", "Restore drill"),
])
@pytest.mark.parametrize("rc", [1, 5, 9, 75, 124])
def test_failure_sends_one_fail_notice_and_keeps_the_code(ops_env, script, job, noun, rc):
    log = "backup.err.log" if job == "backup" else "restore-drill.err.log"
    (ops_env["home"] / log).write_text("cause line\n")
    _fake_python(ops_env, f"exit {rc}\n")
    done = _run(ops_env, script)
    assert done.returncode == rc
    assert Path(ops_env["env"]["FAKE_ARGS"]).read_text().split() == [str(REPO / "hooks" / "vault_backup.py"), job]
    (notice,) = _notices(ops_env)
    argv = notice["argv"]
    assert argv[argv.index("--outcome") + 1] == "fail"
    assert argv[argv.index("--rc") + 1] == str(rc)
    assert "--no-repo-stats" in argv
    assert argv[argv.index("--err-tail-file") + 1] == str(ops_env["home"] / log)
    assert argv[argv.index("--label") + 1] == "Obsidian Brain"
    assert argv[argv.index("--source") + 1] == "scheduled"
    if noun:
        assert argv[argv.index("--noun") + 1] == noun
    else:
        assert "--noun" not in argv


def test_success_sends_nothing_from_the_shell(ops_env):
    _fake_python(ops_env, "exit 0\n")
    assert _run(ops_env, "backup-obsidian-brain.sh").returncode == 0
    assert _notices(ops_env) == []


def test_manual_source_and_empty_log(ops_env):
    _fake_python(ops_env, "exit 3\n")
    done = _run(ops_env, "backup-obsidian-brain.sh", RESTIC_RUN_SOURCE="manual")
    assert done.returncode == 3
    argv = _notices(ops_env)[0]["argv"]
    assert argv[argv.index("--source") + 1] == "manual"
    assert "--err-tail-file" not in argv


def test_missing_interpreter_still_alerts(ops_env):
    done = _run(ops_env, "backup-obsidian-brain.sh",
                OBSIDIAN_BRAIN_BACKUP_PYTHON=str(ops_env["tmp"] / "no-such-python"))
    assert done.returncode == 127
    assert _notices(ops_env)[0]["argv"][3] == "127"


def test_failure_notice_uses_configured_interpreter_without_python3_on_path(ops_env):
    bin_dir = ops_env["tmp"] / "bin"
    bin_dir.mkdir()
    dirname = shutil.which("dirname")
    assert dirname is not None
    (bin_dir / "dirname").symlink_to(dirname)
    _fake_python(ops_env, "exit 6\n")

    done = _run(ops_env, "backup-obsidian-brain.sh", PATH=str(bin_dir))

    assert done.returncode == 6
    (notice,) = _notices(ops_env)
    assert notice["argv"][:4] == ["--outcome", "fail", "--rc", "6"]


def test_missing_notifier_says_not_reported(ops_env):
    ops_env["notify"].unlink()
    _fake_python(ops_env, "exit 6\n")
    done = _run(ops_env, "backup-obsidian-brain.sh")
    assert done.returncode == 6
    assert "was NOT reported" in done.stderr


def test_sigterm_is_forwarded_to_python(ops_env):
    marker = ops_env["tmp"] / "got-term"
    _fake_python(ops_env, textwrap.dedent(f"""
        trap 'touch "{marker}"; exit 143' TERM
        echo started > "{ops_env['tmp']}/started"
        while [ "$SECONDS" -lt 30 ]; do sleep 0.1; done
        exit 99
    """))
    proc = subprocess.Popen(["/bin/bash", str(OPS / "backup-obsidian-brain.sh")], env=ops_env["env"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        deadline = time.monotonic() + 15
        while not (ops_env["tmp"] / "started").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 143
        assert marker.exists()
        (notice,) = _notices(ops_env)
        assert notice["argv"][notice["argv"].index("--rc") + 1] == "143"
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        proc.stdout.close()
        proc.stderr.close()


# --- installer -----------------------------------------------------------------------------


@pytest.fixture
def installer(tmp_path):
    agents = tmp_path / "agents"
    calls = tmp_path / "launchctl-calls"
    stub = tmp_path / "launchctl"
    stub.write_text(f'#!/bin/bash\necho "$@" >> "{calls}"\n'
                    f'[ "$1" = bootstrap ] && [ -f "{tmp_path}/fail-bootstrap" ] && exit 5\nexit 0\n')
    stub.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
           "OBSIDIAN_BRAIN_LAUNCH_AGENTS_DIR": str(agents), "OBSIDIAN_BRAIN_LAUNCHCTL": str(stub),
           "OBSIDIAN_BRAIN_INSTALL_ANY_CHECKOUT": "1",
           "OBSIDIAN_BRAIN_BACKUP_HOME": str(tmp_path / "backup-home")}
    return {"tmp": tmp_path, "agents": agents, "calls": calls, "env": env}


def _install(installer, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/bash", str(OPS / "install-backup-launchd.sh"), *args],
                          env=installer["env"], capture_output=True, text=True, timeout=60)


def test_installer_renders_both_plists(installer):
    done = _install(installer)
    assert done.returncode == 0, done.stderr
    for label in ("ai.obsidian-brain.restic-backup", "ai.obsidian-brain.restore-drill"):
        text = (installer["agents"] / f"{label}.plist").read_text()
        assert "__REPO__" not in text and "__HOME__" not in text
        assert f"{REPO}/ops/" in text and f"{installer['tmp']}/.claude/obsidian-brain/backup" in text
    calls = installer["calls"].read_text().splitlines()
    assert [c.split()[0] for c in calls] == ["bootout", "bootstrap", "bootout", "bootstrap"]
    assert oct((installer["tmp"] / "backup-home").stat().st_mode & 0o777) == "0o700"


def test_installer_only_one_label(installer):
    assert _install(installer, "--only", "ai.obsidian-brain.restore-drill").returncode == 0
    assert [p.name for p in installer["agents"].iterdir()] == ["ai.obsidian-brain.restore-drill.plist"]


@pytest.mark.parametrize("args", [["--only"], ["--only", "ai.other.job"], ["--bogus"]])
def test_installer_usage(installer, args):
    assert _install(installer, *args).returncode == 64


def test_installer_refuses_a_worktree_without_the_override(installer, tmp_path):
    env = {k: v for k, v in installer["env"].items() if k != "OBSIDIAN_BRAIN_INSTALL_ANY_CHECKOUT"}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    main = tmp_path / "main"
    worktree = tmp_path / "linked"
    main.mkdir()

    def git(*args):
        subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(main), *args],
                       env=env, check=True, capture_output=True, text=True, timeout=60)

    def install(checkout, **overrides):
        return subprocess.run(["/bin/bash", str(checkout / "ops" / "install-backup-launchd.sh")],
                              env={**env, **overrides}, capture_output=True, text=True, timeout=60)

    git("init")
    git("config", "--local", "user.name", "Backup Ops Test")
    git("config", "--local", "user.email", "backup-ops@example.invalid")
    shutil.copytree(OPS, main / "ops")
    git("add", "ops")
    git("commit", "-m", "Add backup ops")
    git("worktree", "add", "--detach", str(worktree))

    done = install(worktree)
    assert done.returncode == 64, done.stderr
    assert "worktree" in done.stderr
    done = install(main)
    assert done.returncode == 0, done.stderr
    done = install(worktree, OBSIDIAN_BRAIN_INSTALL_ANY_CHECKOUT="1")
    assert done.returncode == 0, done.stderr


def test_installer_bootstrap_failure_exits_1(installer):
    (installer["tmp"] / "fail-bootstrap").write_text("")
    installer["env"]["OBSIDIAN_BRAIN_INSTALL_ANY_CHECKOUT"] = "1"
    done = subprocess.run(["/bin/bash", str(OPS / "install-backup-launchd.sh"), "--only",
                           "ai.obsidian-brain.restic-backup"], env=installer["env"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 1
    assert "bootstrap failed" in done.stderr


@pytest.mark.parametrize("label,schedule", [
    ("ai.obsidian-brain.restic-backup", {"Hour": 5, "Minute": 45}),
    ("ai.obsidian-brain.restore-drill", {"Weekday": 0, "Hour": 6, "Minute": 15}),
])
def test_plist_schedules(label, schedule):
    import plistlib

    data = plistlib.loads((OPS / "launchd" / f"{label}.plist").read_bytes())
    assert data["Label"] == label
    assert data["StartCalendarInterval"] == schedule
    assert data["EnvironmentVariables"]["PATH"].startswith("/opt/homebrew/bin:")
    assert data["ProgramArguments"][0] == "/bin/bash"
