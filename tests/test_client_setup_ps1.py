"""client/session-reapers-setup.ps1, run with PowerShell 7 against stub programs.

Skipped where there is no `pwsh`. The Windows-only parts (the agent service and
-InstallAdminKey) are not covered here.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "client" / "session-reapers-setup.ps1"
PWSH = os.environ.get("PWSH") or shutil.which("pwsh")
pytestmark = pytest.mark.skipif(not PWSH, reason="PowerShell 7 (pwsh) is not installed")

BEGIN = "# >>> session-reapers (managed; edit the hosts file, not this block) >>>"
END = "# <<< session-reapers <<<"


def run(tmp_path, *args, hosts="desktop 100.64.0.10 alice\n", sshdir="ssh"):
    hosts_file = tmp_path / "hosts"
    hosts_file.write_text(hosts)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in {
        "ssh.exe": f"HOME={tmp_path}/remote exec sh -s\n",
        "ssh-keygen.exe": 'for a; do f=$a; done\necho private > "$f"\necho "ssh-ed25519 AAAAnew session-reapers-test" > "$f.pub"\n',
    }.items():
        (bindir / name).write_text("#!/bin/sh\n" + body)
        (bindir / name).chmod(0o755)
    (tmp_path / "remote").mkdir(exist_ok=True)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    return subprocess.run(
        [PWSH, "-NoProfile", "-File", str(SCRIPT), "-HostsFile", str(hosts_file), "-SshDir", str(tmp_path / sshdir), "-NoAgent", *args],
        env=env, capture_output=True, text=True, timeout=60)


def test_writes_a_config_ssh_accepts_even_with_a_space_in_the_path(tmp_path):
    r = run(tmp_path, "-NoCopy", sshdir="Jane 100% Doe")
    assert r.returncode == 0, r.stderr
    cfg = tmp_path / "Jane 100% Doe" / "config"
    out = subprocess.run(["ssh", "-G", "-F", str(cfg), "desktop"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "hostname 100.64.0.10" in out.stdout and "user alice" in out.stdout


def test_keeps_other_entries_and_accented_letters(tmp_path):
    cfg = tmp_path / "ssh" / "config"
    cfg.parent.mkdir()
    cfg.write_text("Host mine\n    IdentityFile C:/Users/Jos\u00e9/.ssh/id\n", encoding="utf-8")
    for _ in range(2):
        assert run(tmp_path, "-Auth", "password").returncode == 0
    text = cfg.read_text(encoding="utf-8")
    assert "Jos\u00e9/.ssh" in text and text.count("Host desktop") == 1


def test_damaged_markers_are_refused(tmp_path):
    cfg = tmp_path / "ssh" / "config"
    cfg.parent.mkdir()
    text = f"{BEGIN}\nHost a\n\nHost mine\n"
    cfg.write_text(text)
    r = run(tmp_path, "-Auth", "password")
    assert r.returncode != 0 and "pair" in r.stderr
    assert cfg.read_text() == text


def test_installs_the_key_without_joining_it_to_the_last_one(tmp_path):
    auth = tmp_path / "remote" / ".ssh" / "authorized_keys"
    auth.parent.mkdir(parents=True)
    auth.write_text("ssh-ed25519 AAAAexisting")
    for _ in range(2):
        r = run(tmp_path)
        assert r.returncode == 0 and "could not install" not in r.stdout + r.stderr, r.stdout + r.stderr
    assert auth.read_text().splitlines() == ["ssh-ed25519 AAAAexisting", "ssh-ed25519 AAAAnew session-reapers-test"]


def test_refuses_a_user_name_the_bash_version_refuses(tmp_path):
    assert run(tmp_path, "-Auth", "password", hosts="desktop 100.64.0.10 Root\n").returncode != 0
