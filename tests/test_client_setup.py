"""client/session-reapers-setup: config block, key handling, modes.

Runs the real script against a temp ssh dir. ssh-keygen is real where a key is
made (cheap, no network); ssh (key install) and FIDO2 key creation are stubbed so
the tests prove what would be invoked without needing a server or a token.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "client" / "session-reapers-setup"

HOSTS = "desktop 100.64.0.10 desktop\nserver 100.64.0.11 root 2222\n"


def setup(tmp_path, hosts=HOSTS, stubs=()):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.touch()
    for name in stubs:
        p = bindir / name
        p.write_text(f"#!/bin/sh\necho {name} \"$@\" >> {log}\n")
        p.chmod(0o755)
    hosts_file = tmp_path / "hosts"
    hosts_file.write_text(hosts)
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["SSH_DIR"] = str(tmp_path / "ssh")
    env["RC_FILE"] = str(tmp_path / "bashrc")
    return env, hosts_file, log


def run(env, hosts_file, *args):
    return subprocess.run(["bash", str(SCRIPT), str(hosts_file), *args],
                          env=env, capture_output=True, text=True)


def config(tmp_path):
    return (tmp_path / "ssh" / "config").read_text()


def test_writes_host_entries_and_makes_a_key(tmp_path):
    env, hosts, _ = setup(tmp_path)
    r = run(env, hosts, "--no-passphrase", "--no-copy")
    assert r.returncode == 0, r.stderr
    cfg = config(tmp_path)
    assert "Host desktop\n    HostName 100.64.0.10\n    User desktop\n" in cfg
    assert "Port 2222" in cfg and "Port 22\n" not in cfg
    assert f'IdentityFile "{tmp_path}/ssh/id_ed25519_reapers"' in cfg
    assert (tmp_path / "ssh" / "id_ed25519_reapers").exists()
    assert (tmp_path / "ssh" / "id_ed25519_reapers.pub").exists()
    assert oct((tmp_path / "ssh" / "config").stat().st_mode & 0o777) == "0o600"


def test_rerun_is_idempotent_and_keeps_other_config(tmp_path):
    env, hosts, _ = setup(tmp_path)
    (tmp_path / "ssh").mkdir()
    (tmp_path / "ssh" / "config").write_text("Host mine\n    HostName example.org\n")
    assert run(env, hosts, "--no-passphrase", "--no-copy").returncode == 0
    first = config(tmp_path)
    assert run(env, hosts, "--no-passphrase", "--no-copy").returncode == 0
    second = config(tmp_path)
    assert first == second
    assert second.count(">>> session-reapers") == 1
    assert second.startswith("Host mine\n    HostName example.org\n")


def test_existing_key_is_never_overwritten(tmp_path):
    env, hosts, _ = setup(tmp_path)
    assert run(env, hosts, "--no-passphrase", "--no-copy").returncode == 0
    key = tmp_path / "ssh" / "id_ed25519_reapers"
    before = key.read_bytes()
    r = run(env, hosts, "--no-passphrase", "--no-copy")
    assert r.returncode == 0 and "reusing" in r.stdout
    assert key.read_bytes() == before


def test_password_mode_makes_no_key_and_no_identity_lines(tmp_path):
    env, hosts, log = setup(tmp_path, stubs=("ssh", "ssh-keygen"))
    r = run(env, hosts, "--auth", "password")
    assert r.returncode == 0, r.stderr
    cfg = config(tmp_path)
    assert "Host desktop" in cfg
    assert "IdentityFile" not in cfg and "IdentitiesOnly" not in cfg
    assert log.read_text() == ""  # neither ssh-keygen nor ssh ran
    assert not (tmp_path / "ssh" / "id_ed25519_reapers").exists()


def fake_remote_ssh(tmp_path, home):
    """An `ssh` stand-in that logs its arguments and runs the stdin script
    locally with HOME=home -- so the real remote-side install script runs."""
    log = tmp_path / "ssh-calls.log"
    p = tmp_path / "bin" / "ssh"
    p.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        f'HOME={home} exec sh -s\n'
    )
    p.chmod(0o755)
    return log


def test_copy_installs_public_key_on_each_host_and_is_idempotent(tmp_path):
    env, hosts, _ = setup(tmp_path)
    home = tmp_path / "remote-home"
    home.mkdir()
    log = fake_remote_ssh(tmp_path, home)
    assert run(env, hosts, "--no-passphrase").returncode == 0
    calls = log.read_text().splitlines()
    assert len(calls) == 2
    assert "-p 22 desktop@100.64.0.10" in calls[0]
    assert "-p 2222 root@100.64.0.11" in calls[1]
    pub = (tmp_path / "ssh" / "id_ed25519_reapers.pub").read_text().strip()
    auth = home / ".ssh" / "authorized_keys"
    assert auth.read_text().splitlines() == [pub]  # installed twice, stored once
    assert oct(auth.stat().st_mode & 0o777) == "0o600"
    assert oct((home / ".ssh").stat().st_mode & 0o777) == "0o700"


def test_failed_copy_warns_but_does_not_abort(tmp_path):
    env, hosts, _ = setup(tmp_path)
    bad = tmp_path / "bin" / "ssh"
    bad.write_text("#!/bin/sh\nexit 255\n")
    bad.chmod(0o755)
    r = run(env, hosts, "--no-passphrase")
    assert r.returncode == 0
    assert r.stderr.count("could not install the key") == 2


def test_comma_separated_aliases_become_one_host_entry(tmp_path):
    env, hosts, _ = setup(tmp_path, hosts="hub,desktop 100.64.0.10 desktop\n")
    assert run(env, hosts, "--no-passphrase", "--no-copy").returncode == 0
    assert "Host hub desktop\n    HostName 100.64.0.10" in config(tmp_path)


def test_check_reports_post_quantum_or_not_and_offers_no_key(tmp_path):
    env, hosts, log = setup(tmp_path)
    ssh = tmp_path / "bin" / "ssh"
    ssh.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        'case "$*" in\n'
        '  *100.64.0.10*) echo "debug1: kex: algorithm: mlkem768x25519-sha256" >&2 ;;\n'
        '  *) echo "debug1: kex: algorithm: curve25519-sha256" >&2 ;;\n'
        'esac\n'
    )
    ssh.chmod(0o755)
    r = run(env, hosts, "--check")
    assert "desktop: post-quantum key exchange (mlkem768x25519-sha256)" in r.stdout
    assert "server: NOT post-quantum (curve25519-sha256)" in r.stdout
    assert r.returncode == 1  # one host is not post-quantum
    assert "PreferredAuthentications=none" in log.read_text()
    assert not (tmp_path / "ssh").exists()  # --check writes nothing


def test_fido2_makes_a_resident_verify_required_sk_key(tmp_path):
    env, hosts, log = setup(tmp_path, stubs=("ssh-keygen",))
    r = run(env, hosts, "--fido2", "--no-copy")
    assert r.returncode == 0, r.stderr
    args = log.read_text()
    assert "-t ed25519-sk" in args and "-O resident" in args and "-O verify-required" in args


def test_invalid_host_lines_are_rejected_before_anything_is_written(tmp_path):
    for bad in ("a b", "bad/alias 1.2.3.4 u", "a 1.2.3.4 Root", "a 1.2.3.4 u 99999",
                "a host;rm u", "a * u"):
        env, hosts, _ = setup(tmp_path, hosts=bad + "\n")
        r = run(env, hosts, "--no-passphrase", "--no-copy")
        assert r.returncode != 0, bad
        assert not (tmp_path / "ssh").exists(), bad


def test_dry_run_writes_nothing(tmp_path):
    env, hosts, log = setup(tmp_path, stubs=("ssh",))
    r = run(env, hosts, "--dry-run", "--no-passphrase")
    assert r.returncode == 0
    assert "Host desktop" in r.stdout
    assert not (tmp_path / "ssh").exists()
    assert log.read_text() == ""


def test_keychain_block_is_idempotent(tmp_path):
    env, hosts, _ = setup(tmp_path)
    for _ in range(2):
        assert run(env, hosts, "--no-passphrase", "--no-copy", "--keychain").returncode == 0
    rc = (tmp_path / "bashrc").read_text()
    assert rc.count("keychain --eval") == 1


def test_incompatible_options_are_refused(tmp_path):
    env, hosts, _ = setup(tmp_path)
    assert run(env, hosts, "--auth", "password", "--fido2").returncode != 0
    assert run(env, hosts, "--fido2", "--keychain").returncode != 0
    assert run(env, hosts, "--auth", "bogus").returncode != 0


BEGIN = "# >>> session-reapers (managed; edit the hosts file, not this block) >>>"
END = "# <<< session-reapers <<<"


def test_a_space_in_the_path_leaves_a_config_ssh_accepts(tmp_path):
    env, hosts, _ = setup(tmp_path)
    env["SSH_DIR"] = str(tmp_path / "Jane 100% Doe")
    env["RC_FILE"] = str(tmp_path / "rc")
    r = run(env, hosts, "--no-passphrase", "--no-copy", "--keychain")
    assert r.returncode == 0, r.stderr
    cfg = tmp_path / "Jane 100% Doe" / "config"
    out = subprocess.run(["ssh", "-G", "-F", str(cfg), "desktop"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "hostname 100.64.0.10" in out.stdout and "Jane 100%" in out.stdout
    assert subprocess.run(["bash", "-n", str(tmp_path / "rc")]).returncode == 0


def test_a_key_file_without_a_final_newline_keeps_its_last_key(tmp_path):
    home = tmp_path / "remote"
    (home / ".ssh").mkdir(parents=True)
    auth = home / ".ssh" / "authorized_keys"
    auth.write_text("ssh-ed25519 AAAAexisting")
    env, hosts, _ = setup(tmp_path, hosts="desktop 100.64.0.10 alice\n")
    ssh = tmp_path / "bin" / "ssh"
    ssh.parent.mkdir(exist_ok=True)
    ssh.write_text(f"#!/bin/sh\nHOME={home} exec sh -s\n")
    ssh.chmod(0o755)
    env["PATH"] = f"{ssh.parent}:{env['PATH']}"
    assert run(env, hosts, "--no-passphrase").returncode == 0
    pub = (tmp_path / "ssh" / "id_ed25519_reapers.pub").read_text().strip()
    assert auth.read_text().splitlines() == ["ssh-ed25519 AAAAexisting", pub]


def test_damaged_markers_are_refused_and_nothing_is_lost(tmp_path):
    for text in (f"{BEGIN}\nHost a\n\nHost mine\n", f"Host mine\n{END}\n", f"{BEGIN}\n{END}\n{BEGIN}\n{END}\nHost mine\n"):
        env, hosts, _ = setup(tmp_path)
        cfg = tmp_path / "ssh" / "config"
        cfg.parent.mkdir(exist_ok=True)
        cfg.write_text(text)
        r = run(env, hosts, "--auth", "password")
        assert r.returncode != 0 and "do not pair up" in r.stderr
        assert cfg.read_text() == text


def test_a_symlinked_config_stays_a_symlink(tmp_path):
    env, hosts, _ = setup(tmp_path)
    real = tmp_path / "dotfiles"
    real.write_text("Host mine\n")
    real.chmod(0o640)
    (tmp_path / "ssh").mkdir(exist_ok=True)
    (tmp_path / "ssh" / "config").symlink_to(real)
    assert run(env, hosts, "--auth", "password").returncode == 0
    assert (tmp_path / "ssh" / "config").is_symlink()
    assert "Host mine" in real.read_text() and "Host desktop" in real.read_text()
    assert real.stat().st_mode & 0o777 == 0o640


def test_check_goes_on_past_a_host_that_does_not_answer(tmp_path):
    env, hosts, log = setup(tmp_path, stubs=("ssh",))
    r = run(env, hosts, "--check")
    assert r.returncode == 1
    assert "desktop: could not connect" in r.stdout and "server: could not connect" in r.stdout


def test_a_hosts_file_with_windows_line_endings_works(tmp_path):
    env, hosts, _ = setup(tmp_path, hosts="desktop 100.64.0.10 alice\r\n")
    assert run(env, hosts, "--auth", "password").returncode == 0
    assert "User alice\n" in config(tmp_path)
