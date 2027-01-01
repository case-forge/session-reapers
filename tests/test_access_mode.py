"""server/access-mode.sh: open / private / confirm, against stubbed system tools.

The stubs log every call so the tests can prove the safety order: the
rollback is armed before the listener changes, and a refused or failed switch
leaves nothing behind.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "server" / "access-mode.sh"


def make_env(tmp_path, *, ip_out="3: tailscale0    inet 100.64.0.10/32 scope global tailscale0",
             sshd_ok=True, socket_active=False, socket_enabled=None, extra_listen="", run_ok=True,
             reload_ok=True, listen="100.64.0.10:22 (Stream)"):
    socket_enabled = socket_active if socket_enabled is None else socket_enabled
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.touch()

    def stub(name, body):
        p = bindir / name
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(0o755)

    stub("ip", f"echo 'ip' \"$@\" >> {log}\ncat <<'EOF'\n{ip_out}\nEOF\n")
    conf = tmp_path / "sshd_config.d" / "00-session-reapers.conf"
    stub("sshd", f"echo sshd \"$@\" >> {log}\n"
                 f'[ "$1" != -T ] || {{ awk \'$1 == "ListenAddress" {{ print "listenaddress " $2 ":22" }}\' {conf}; printf "{extra_listen}"; }}\n'
                 f"exit {0 if sshd_ok else 1}\n")
    stub("systemd-run", f"echo systemd-run \"$@\" >> {log}\nexit {0 if run_ok else 1}\n")
    stub(
        "systemctl",
        f'echo systemctl "$@" >> {log}\n'
        f'if [ "$1 $2 $3" = "is-active --quiet ssh.socket" ]; then exit {0 if socket_active else 3}; fi\n'
        f'if [ "$1 $2 $3" = "is-enabled --quiet ssh.socket" ]; then exit {0 if socket_enabled else 1}; fi\n'
        f'if [ "$1" = show ]; then echo "{listen}"; fi\n'
        f'if [ "$1" = reload-or-restart ]; then exit {0 if reload_ok else 1}; fi\n'
        'exit 0\n',
    )
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["SR_SSHD_DROPIN_DIR"] = str(tmp_path / "sshd_config.d")
    env["SR_UNIT_DIR"] = str(tmp_path / "units")
    env["SR_STATE_DIR"] = str(tmp_path / "state")
    return env, log


def run(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)


def dropin(tmp_path):
    return tmp_path / "sshd_config.d" / "00-session-reapers.conf"


def pending(tmp_path):
    return (tmp_path / "state" / "pending").exists()


def boot_unit(tmp_path):
    return tmp_path / "units" / "session-reapers-boot-rollback.service"


def service_dropin(tmp_path):
    return tmp_path / "units" / "ssh.service.d" / "00-session-reapers.conf"


def calls(log):
    return log.read_text().splitlines()


def test_private_listens_only_on_the_private_address(tmp_path):
    env, log = make_env(tmp_path)
    r = run(env, "private")
    assert r.returncode == 0, r.stderr
    assert "ListenAddress 100.64.0.10" in dropin(tmp_path).read_text()
    assert "PasswordAuthentication" not in dropin(tmp_path).read_text()


def test_private_arms_rollback_before_reloading_sshd(tmp_path):
    env, log = make_env(tmp_path)
    assert run(env, "private").returncode == 0
    c = calls(log)
    armed = next(i for i, l in enumerate(c) if l.startswith("systemd-run"))
    reloaded = next(i for i, l in enumerate(c) if l.startswith("systemctl reload"))
    assert armed < reloaded
    assert "--on-active=120s" in c[armed] and "AccuracySec=1s" in c[armed]
    assert "session-reapers-rollback" in c[armed]


def test_private_refuses_when_no_private_address(tmp_path):
    env, log = make_env(tmp_path, ip_out="3: tailscale0    inet 192.168.1.5/24 scope global tailscale0")
    r = run(env, "private")
    assert r.returncode != 0
    assert "nothing changed" in r.stderr
    assert not dropin(tmp_path).exists()
    assert not any(l.startswith(("systemd-run", "systemctl reload")) for l in calls(log))


def test_private_refuses_when_interface_missing(tmp_path):
    env, log = make_env(tmp_path, ip_out="")
    r = run(env, "private")
    assert r.returncode != 0 and not dropin(tmp_path).exists()


def test_bad_sshd_config_is_reverted(tmp_path):
    env, log = make_env(tmp_path, sshd_ok=False)
    r = run(env, "private")
    assert r.returncode != 0
    assert not dropin(tmp_path).exists()
    assert not any(l.startswith("systemd-run") for l in calls(log))


def test_keys_only_disables_password_logins(tmp_path):
    env, log = make_env(tmp_path)
    assert run(env, "private", "--keys-only").returncode == 0
    text = dropin(tmp_path).read_text()
    assert "PasswordAuthentication no" in text
    assert "KbdInteractiveAuthentication no" in text


def test_socket_activated_ssh_gets_a_socket_dropin(tmp_path):
    env, log = make_env(tmp_path, socket_active=True)
    assert run(env, "private").returncode == 0
    sock = (tmp_path / "units" / "ssh.socket.d" / "00-session-reapers.conf").read_text()
    assert "ListenStream=\n" in sock  # resets the inherited public listener
    assert "ListenStream=100.64.0.10:22" in sock
    c = calls(log)  # the running service holds the old public socket, so it has to stop too
    assert c.index("systemctl stop ssh.socket ssh.service") < c.index("systemctl start ssh.socket")


def test_open_removes_everything_it_wrote(tmp_path):
    env, log = make_env(tmp_path, socket_active=True)
    assert run(env, "private", "--keys-only").returncode == 0
    assert run(env, "open").returncode == 0
    assert not dropin(tmp_path).exists()
    assert not (tmp_path / "units" / "ssh.socket.d" / "00-session-reapers.conf").exists()


def test_open_keys_only_keeps_only_the_password_setting(tmp_path):
    env, log = make_env(tmp_path)
    assert run(env, "open", "--keys-only").returncode == 0
    text = dropin(tmp_path).read_text()
    assert "PasswordAuthentication no" in text and "ListenAddress" not in text


def test_confirm_cancels_the_rollback(tmp_path):
    env, log = make_env(tmp_path)
    assert run(env, "private").returncode == 0
    assert pending(tmp_path) and boot_unit(tmp_path).exists()
    log.write_text("")
    assert run(env, "confirm").returncode == 0
    assert "systemctl stop session-reapers-rollback.timer" in calls(log)
    assert not pending(tmp_path) and not boot_unit(tmp_path).exists()
    assert "ListenAddress" in dropin(tmp_path).read_text()


def test_confirm_says_so_when_there_is_nothing_to_confirm(tmp_path):
    env, log = make_env(tmp_path)
    r = run(env, "confirm")
    assert r.returncode != 0 and "nothing to confirm" in r.stderr


def test_custom_cidr_and_interface(tmp_path):
    env, log = make_env(tmp_path, ip_out="5: wg0    inet 10.8.0.2/24 scope global wg0")
    r = run(env, "private", "--iface", "wg0", "--cidr", "10.8.0.0/24")
    assert r.returncode == 0, r.stderr
    assert "ListenAddress 10.8.0.2" in dropin(tmp_path).read_text()


def test_rejects_unknown_mode_and_short_rollback(tmp_path):
    env, _ = make_env(tmp_path)
    assert run(env, "sideways").returncode != 0
    assert run(env, "private", "--rollback-seconds", "5").returncode != 0


def test_a_reboot_also_undoes_an_unconfirmed_switch(tmp_path):
    env, log = make_env(tmp_path)
    assert run(env, "private").returncode == 0
    unit = boot_unit(tmp_path).read_text()
    assert f"{tmp_path}/state/access-mode.sh rollback" in unit
    assert "systemctl enable session-reapers-boot-rollback.service" in calls(log)
    assert run(env, "rollback").returncode == 0
    assert not dropin(tmp_path).exists() and not service_dropin(tmp_path).exists()
    assert not pending(tmp_path) and not boot_unit(tmp_path).exists()


def test_rollback_after_confirm_does_nothing(tmp_path):
    env, log = make_env(tmp_path)
    assert run(env, "private").returncode == 0 and run(env, "confirm").returncode == 0
    assert run(env, "rollback").returncode == 0
    assert dropin(tmp_path).exists()


def test_rollback_keeps_password_logins_off(tmp_path):
    env, log = make_env(tmp_path)
    assert run(env, "open", "--keys-only").returncode == 0
    before = dropin(tmp_path).read_text()
    assert run(env, "private").returncode == 0
    assert run(env, "private", "--rollback-seconds", "60").returncode == 0  # a second try must not become the fallback
    assert run(env, "rollback").returncode == 0
    assert dropin(tmp_path).read_text() == before


def test_a_rejected_switch_keeps_password_logins_off(tmp_path):
    env, _ = make_env(tmp_path)
    assert run(env, "open", "--keys-only").returncode == 0
    env, _ = make_env(tmp_path, sshd_ok=False)
    assert run(env, "private").returncode != 0
    assert "PasswordAuthentication no" in dropin(tmp_path).read_text()


def test_private_is_refused_while_another_listen_address_keeps_ssh_public(tmp_path):
    env, log = make_env(tmp_path, extra_listen="listenaddress 0.0.0.0:22\\n")
    r = run(env, "private")
    assert r.returncode != 0 and "0.0.0.0:22" in r.stderr
    assert not dropin(tmp_path).exists() and not pending(tmp_path)


def test_a_rollback_that_cannot_be_armed_undoes_the_switch(tmp_path):
    env, log = make_env(tmp_path, run_ok=False)
    assert run(env, "private").returncode != 0
    assert not dropin(tmp_path).exists() and not pending(tmp_path) and not boot_unit(tmp_path).exists()
    assert not any("reload-or-restart" in l for l in calls(log))


def test_a_failed_reload_undoes_the_switch_and_starts_sshd(tmp_path):
    env, log = make_env(tmp_path, reload_ok=False)
    assert run(env, "private").returncode != 0
    assert not dropin(tmp_path).exists()
    assert calls(log)[-1] == "systemctl restart ssh.service"


def test_a_failed_socket_is_still_brought_back(tmp_path):
    env, log = make_env(tmp_path, socket_active=True)
    assert run(env, "private").returncode == 0
    env, log = make_env(tmp_path, socket_active=False, socket_enabled=False)
    log.write_text("")
    assert run(env, "rollback").returncode == 0
    assert "systemctl start ssh.socket" in calls(log)


def test_a_socket_that_stays_public_undoes_the_switch(tmp_path):
    env, log = make_env(tmp_path, socket_active=True, listen="0.0.0.0:22 (Stream)")
    r = run(env, "private")
    assert r.returncode != 0 and "0.0.0.0:22" in r.stderr
    assert not dropin(tmp_path).exists()


def test_private_makes_sshd_keep_trying_until_the_network_is_up(tmp_path):
    env, log = make_env(tmp_path)
    assert run(env, "private").returncode == 0
    text = service_dropin(tmp_path).read_text()
    assert "Restart=always" in text and "RestartPreventExitStatus=\n" in text
