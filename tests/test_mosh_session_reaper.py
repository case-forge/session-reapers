"""scripts/mosh-session-reaper.sh: which login is closed, and which never is.

The real script runs against a stubbed process list, a stubbed `stat` and a
stand-in for /proc, in dry-run. The holder of each login is a live process,
because the script skips any candidate failing `kill -0`.

* Only a process whose parent is sshd or mosh-server is a login. A console or
  desktop terminal must never be a candidate.
* The process closed is that parent, not the shell: an interactive shell
  ignores SIGTERM.
* A connection younger than MOSH_REAPER_MIN_AGE_TO_WIN neither wins nor is
  reaped, so a short automation connection cannot end a person's login.
"""
from __future__ import annotations

import os
import pathlib
import pty
import subprocess
import tempfile
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "mosh-session-reaper.sh"


def login_process():
    return subprocess.Popen(["sleep", "300"])


@pytest.fixture
def live_pids():
    """Three real, harmless PIDs. Dry-run never signals them; we reap them."""
    procs = [login_process() for _ in range(3)]
    yield [p.pid for p in procs]
    for p in procs:
        p.kill()
        p.wait()


def run_reaper(tmp_path, who_lines, **env):
    result = run_raw(tmp_path, who_lines, **env)
    assert result.returncode == 0, f"script failed: {result.stderr}"
    return result.stdout


def run_raw(tmp_path, rows, **env):
    """rows: dicts from mosh_line/ssh_line/other. Every login gets a shell with PID 9000000+n."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    procs, stats = {}, []
    for n, row in enumerate(rows):
        shell = 9_000_000 + n
        age = subprocess.run(["ps", "-o", "etimes=", "-p", str(row["pid"])], capture_output=True, text=True).stdout.strip() or "0"
        procs[row["pid"]] = f'{row["pid"]} 1 ? {age} {row["holder"]}'
        procs[shell] = f'{shell} {row["pid"]} {row["tty"]} {age} {row.get("child", "bash")}'
        stats.append(f'  /dev/{row["tty"]}) echo {int(time.time()) - row["idle"]} ;;')
        (tmp_path / "proc" / str(shell)).mkdir(parents=True, exist_ok=True)
        source = f'SSH_CONNECTION={row["ip"]} 50000 192.0.2.1 22\0' if row["ip"] else ""
        (tmp_path / "proc" / str(shell) / "environ").write_text("TERM=xterm\0" + source)
    stubs = {
        "ps": "cat <<'EOF'\n" + "\n".join(procs.values()) + "\nEOF\n",
        "stat": 'case "$3" in\n' + "\n".join(stats) + "\n  *) exit 1 ;;\nesac\n",
    }
    for name, body in stubs.items():
        (bindir / name).write_text("#!/bin/sh\n" + body)
        (bindir / name).chmod(0o755)
    child_env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "MOSH_REAPER_DRY_RUN": "1",
                 "MOSH_REAPER_PROC": str(tmp_path / "proc"), **env}
    return subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=child_env, timeout=30)


def other(holder, tty, idle, pid, ip, **more):
    seconds = 0 if idle == "." else 999999 if idle == "old" else int(idle[:2]) * 3600 + int(idle[3:]) * 60
    return {"holder": holder, "tty": tty, "idle": seconds, "pid": pid, "ip": ip, **more}


def mosh_line(tty, idle, pid, ip):
    return other("mosh-server", tty, idle, pid, ip)


def ssh_line(tty, idle, pid, ip):
    return other("sshd-session", tty, idle, pid, ip)


@pytest.mark.parametrize("row", [
    {"holder": "gnome-terminal-", "tty": "pts/3"},            # a desktop terminal
    {"holder": "login", "tty": "tty2"},                       # a console
    {"holder": "tmux: server", "tty": "pts/3"},               # a pane started from a remote login
    {"holder": "sshd-session", "tty": "?"},                   # a command or tunnel with no terminal
    {"holder": "sshd", "tty": "pts/3", "child": "sshd"},      # sshd run by hand in a terminal
    {"holder": "sshd-session", "tty": "pts/3", "ip": None},   # no address to judge by
    {"holder": "sshd-session", "tty": "pts/3", "ip": "UNKNOWN"},
])
def test_what_is_not_a_remote_login_is_left_alone(tmp_path, live_pids, row):
    local, active, idle = live_pids
    row = {"ip": "198.51.100.20", "idle": 999999, "pid": local, **row}
    stdout = run_reaper(tmp_path, [row, mosh_line("pts/7", ".", active, "192.0.2.10"), mosh_line("pts/9", "00:05", idle, "198.51.100.20")])
    assert f"pid {local} on" not in stdout
    assert f"reaping mosh pid {idle}" in stdout and f"pid {active} on" not in stdout


def test_older_sshd_has_one_process_name(tmp_path, live_pids):
    a, b, _ = live_pids
    stdout = run_reaper(tmp_path, [other("sshd", "pts/1", ".", a, "192.0.2.10"), other("sshd", "pts/2", "00:05", b, "192.0.2.10")])
    assert f"reaping ssh pid {b}" in stdout and f"pid {a} on" not in stdout


def test_a_local_pid_is_reapable_when_presented_as_a_remote_session(tmp_path, live_pids):
    """Non-vacuity control for the absence assertion above.

    Same PID, same harness, described as a remote mosh client instead of a
    local display: it must now be reaped. Without this, "the local PID never
    appears in the output" would also pass if the script reaped nothing at all.
    """
    local, active, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            mosh_line("pts/3", ".", active, "192.0.2.10"),
            mosh_line("pts/4", "00:05", local, "198.51.100.20"),
        ],
    )
    assert f"reaping mosh pid {local}" in stdout


def test_automation_ssh_cannot_evict_a_human_mosh_session(tmp_path, live_pids):
    ssh_pid, mosh_pid, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            mosh_line("pts/7", "00:10", mosh_pid, "198.51.100.20"),
            ssh_line("pts/8", ".", ssh_pid, "203.0.113.30"),
        ],
        MOSH_REAPER_PROTOS="mosh",
    )
    assert stdout.strip() == "", f"expected no reaping, got: {stdout}"


def test_default_protos_still_let_ssh_win_the_slot(tmp_path, live_pids):
    """Documents why a desktop box must set MOSH_REAPER_PROTOS=mosh.

    Under the default both protocols contest, so the always-0s-idle SSH
    connection takes the survivor slot and the human's mosh attachment loses.
    Pinning it here means changing the default is a deliberate act.
    """
    ssh_pid, mosh_pid, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            mosh_line("pts/7", "00:10", mosh_pid, "198.51.100.20"),
            ssh_line("pts/8", ".", ssh_pid, "203.0.113.30"),
        ],
    )
    assert f"reaping mosh pid {mosh_pid}" in stdout


def test_two_mosh_clients_keep_exactly_the_active_one(tmp_path, live_pids):
    """The behaviour actually wanted: one interactive client owns the terminal."""
    active, idle, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            mosh_line("pts/7", ".", active, "192.0.2.10"),
            mosh_line("pts/9", "00:05", idle, "198.51.100.20"),
        ],
        MOSH_REAPER_PROTOS="mosh",
    )
    assert f"reaping mosh pid {idle}" in stdout
    assert f"reaping mosh pid {active}" not in stdout


def test_min_age_to_win_protects_a_fresh_session_from_a_fresh_connection(tmp_path, live_pids):
    """A person's session against automation, with the age floor set: both mosh and
    ssh contest (no PROTOS restriction needed), and a fresh 0s-idle ssh
    connection must not evict a fresh mosh session while both are still
    under the age floor -- neither gets reaped."""
    mosh_pid, ssh_pid, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            mosh_line("pts/7", ".", mosh_pid, "198.51.100.20"),
            ssh_line("pts/8", ".", ssh_pid, "203.0.113.30"),
        ],
        MOSH_REAPER_MIN_AGE_TO_WIN="300",
    )
    assert stdout.strip() == "", f"expected no reaping while both are under the age floor, got: {stdout}"


def test_min_age_to_win_still_lets_a_stale_session_be_reaped_once_eligible(tmp_path):
    """The floor only ever delays a kill until both sides are old enough to
    be judged -- it must not permanently protect a genuinely stale session
    once a real, now-eligible replacement exists. Spawned directly (not via
    the live_pids fixture) so the two processes have distinct, controllable
    ages instead of the fixture's near-simultaneous ones."""
    old = login_process()
    time.sleep(1.2)
    new = login_process()
    time.sleep(1.2)
    try:
        stdout = run_reaper(
            tmp_path,
            [
                mosh_line("pts/7", "00:10", old.pid, "198.51.100.20"),
                ssh_line("pts/8", ".", new.pid, "203.0.113.30"),
            ],
            MOSH_REAPER_MIN_AGE_TO_WIN="1",
        )
    finally:
        old.kill()
        old.wait()
        new.kill()
        new.wait()
    assert f"reaping mosh pid {old.pid}" in stdout


def test_loopback_is_ignored(tmp_path, live_pids):
    loop_pid, mosh_pid, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            mosh_line("pts/7", "00:10", mosh_pid, "198.51.100.20"),
            ssh_line("pts/8", ".", loop_pid, "127.0.0.1"),
        ],
    )
    assert str(loop_pid) not in stdout
    assert f"reaping mosh pid {mosh_pid}" not in stdout


def _two_logins(tmp_path, **env):
    """An older login that is in active use and a newer one that has sat idle for ten minutes."""
    old = login_process()
    time.sleep(1.2)
    new = login_process()
    time.sleep(1.2)
    try:
        stdout = run_reaper(
            tmp_path,
            [
                ssh_line("pts/7", ".", old.pid, "198.51.100.20"),
                ssh_line("pts/8", "00:10", new.pid, "203.0.113.30"),
            ],
            MOSH_REAPER_MIN_AGE_TO_WIN="1",
            **env,
        )
    finally:
        for p in (old, new):
            p.kill()
            p.wait()
    return old.pid, new.pid, stdout


def test_rank_newest_ends_the_older_login_even_when_it_is_the_active_one(tmp_path):
    """One login at a time: signing in elsewhere closes the login left open on the first device."""
    old_pid, new_pid, stdout = _two_logins(tmp_path, MOSH_REAPER_RANK="newest")
    assert f"reaping ssh pid {old_pid}" in stdout and f"pid {new_pid} on" not in stdout


def test_rank_defaults_to_idle_so_the_active_login_still_wins(tmp_path):
    old_pid, new_pid, stdout = _two_logins(tmp_path)
    assert f"reaping ssh pid {new_pid}" in stdout and f"pid {old_pid} on" not in stdout


def test_rank_newest_never_lets_a_connection_under_the_age_floor_win(tmp_path, live_pids):
    """A fresh automation connection is the newest of all, and must not end a person's login."""
    human, automation, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [ssh_line("pts/7", "00:05", human, "198.51.100.20"), ssh_line("pts/8", ".", automation, "203.0.113.30")],
        MOSH_REAPER_RANK="newest",
        MOSH_REAPER_MIN_AGE_TO_WIN="300",
    )
    assert stdout.strip() == ""


def test_an_unknown_rank_is_refused(tmp_path, live_pids):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    result = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env={**os.environ, "MOSH_REAPER_RANK": "oldest", "MOSH_REAPER_DRY_RUN": "1"}, timeout=30)
    assert result.returncode == 2 and "idle or newest" in result.stderr


@pytest.mark.parametrize("name,value", [
    ("KEEP", "0"), ("KEEP", "-1"), ("KEEP", "two"), ("KEEP", "2 # me and bob"), ("KEEP", "99999999999999999999"),
    ("MIN_AGE_TO_WIN", "soon"), ("MIN_AGE_TO_WIN", "-5"), ("MIN_AGE_TO_WIN", "08"),
    ("PROTOS", "mosh, ssh"), ("PROTOS", "telnet"),
])
def test_a_bad_setting_is_refused_and_closes_nothing(tmp_path, live_pids, name, value):
    a, b, _ = live_pids
    lines = [mosh_line("pts/7", ".", a, "192.0.2.10"), mosh_line("pts/9", "00:05", b, "198.51.100.20")]
    r = run_raw(tmp_path, lines, **{f"MOSH_REAPER_{name}": value})
    assert r.returncode == 2 and name in r.stderr
    assert "reaping" not in r.stdout


def test_keep_two_keeps_two(tmp_path, live_pids):
    a, b, c = live_pids
    stdout = run_reaper(tmp_path, [
        mosh_line("pts/1", ".", a, "192.0.2.10"), mosh_line("pts/2", "00:05", b, "192.0.2.10"),
        mosh_line("pts/3", "00:10", c, "192.0.2.10")], MOSH_REAPER_KEEP="2")
    assert stdout.count("reaping") == 1 and f"reaping mosh pid {c}" in stdout


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_a_shared_connection_is_as_active_as_its_busiest_terminal(tmp_path, live_pids, order):
    shared, other, _ = live_pids
    rows = [ssh_line("pts/7", ".", shared, "192.0.2.10"), ssh_line("pts/8", "05:00", shared, "192.0.2.10")]
    stdout = run_reaper(tmp_path, [rows[i] for i in order] + [ssh_line("pts/9", "00:05", other, "192.0.2.11")])
    assert f"reaping ssh pid {other}" in stdout and f"pid {shared} on" not in stdout


def test_ipv6_logins_take_part(tmp_path, live_pids):
    a, b, _ = live_pids
    stdout = run_reaper(tmp_path, [
        ssh_line("pts/7", ".", a, "2001:db8::1"), ssh_line("pts/8", "00:05", b, "2001:db8::2")])
    assert f"reaping ssh pid {b}" in stdout


def test_without_dry_run_it_closes_the_stale_login_and_only_that(tmp_path):
    stale, active = login_process(), login_process()
    (tmp_path / "bin").mkdir()
    cat = tmp_path / "bin" / "systemd-cat"
    cat.write_text("#!/bin/sh\ncat >/dev/null\n")
    cat.chmod(0o755)
    try:
        run_reaper(tmp_path, [
            mosh_line("pts/7", ".", active.pid, "192.0.2.10"), mosh_line("pts/8", "00:05", stale.pid, "192.0.2.11"),
        ], MOSH_REAPER_DRY_RUN="0")
        assert stale.wait(timeout=5) == -15
        assert active.poll() is None
    finally:
        for p in (stale, active):
            p.kill()
            p.wait()
