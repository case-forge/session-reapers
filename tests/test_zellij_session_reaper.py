"""Guards for scripts/zellij-session-reaper.sh's candidate selection.

The safety-critical decision is the hard exclusion: the zellij daemon (no
controlling tty) must never be a reap candidate under any code path -- it is
the thing every pane actually runs under, not just the currently-attached
client. That constraint is enforced structurally (a process with tty=="?"
never even enters the candidate map), not by a runtime check that could be
bypassed, so the test proving it is a *non-vacuity* pair: the same pid is
first shown with no tty (must never appear) and then, as a control, shown
with a real tty (must now be reapable) -- without the control, "the daemon
pid never appears in stdout" would also pass if the script reaped nothing at
all.

These run the real shipped script against stubbed `ps` and `stat` on PATH, in
dry-run, so they exercise the parsing that actually deploys rather than a
reimplementation of it. The stub emits live PIDs because the script skips any
candidate failing `kill -0`; with invented PIDs every assertion about what
does *or* does not get reaped would pass vacuously.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "zellij-session-reaper.sh"


@pytest.fixture
def live_pids():
    """Three real, harmless PIDs. Dry-run never signals them; we reap them."""
    procs = [subprocess.Popen(["sleep", "300"]) for _ in range(3)]
    yield [p.pid for p in procs]
    for p in procs:
        p.kill()
        p.wait()


def run_reaper(tmp_path, ps_rows, atimes, expect=0, **env):
    """ps_rows: list of "pid tty comm" strings. atimes: {tty: idle_seconds}."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)

    ps = bindir / "ps"
    ps.write_text("#!/bin/sh\ncat <<'PSEOF'\n" + "\n".join(ps_rows) + "\nPSEOF\n")
    ps.chmod(0o755)

    # Real `stat -c %X <path>` reads a real device's access time. The stub
    # takes its place so tests don't depend on which ptys happen to be
    # allocated on the box running them -- it maps "/dev/<tty>" to a canned
    # atime computed from the requested idle_seconds, same technique
    # test_mosh_session_reaper.py uses to stub `who` rather than reimplement
    # its parsing.
    now = int(time.time())
    cases = "\n".join(
        f'  "/dev/{tty}") echo {now - idle} ;;' for tty, idle in atimes.items()
    )
    stat_script = (
        "#!/bin/sh\n"
        "case \"$3\" in\n"
        f"{cases}\n"
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    stat = bindir / "stat"
    stat.write_text(stat_script)
    stat.chmod(0o755)

    child_env = dict(os.environ)
    child_env["PATH"] = f"{bindir}:{child_env['PATH']}"
    child_env["ZELLIJ_REAPER_DRY_RUN"] = "1"
    child_env.update(env)

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        env=child_env,
        timeout=30,
    )
    assert result.returncode == expect, f"script exited {result.returncode}: {result.stderr}"
    return result.stdout


def test_daemon_with_no_controlling_tty_is_never_a_reap_candidate(tmp_path, live_pids):
    daemon, active, idle = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            f"{daemon} ?      zellij",
            f"{active} pts/7  zellij",
            f"{idle} pts/9  zellij",
        ],
        {"pts/7": 0, "pts/9": 600},
    )
    assert str(daemon) not in stdout, "daemon (no controlling tty) was a reap target"
    assert f"reaping zellij client pid {idle}" in stdout
    assert f"reaping zellij client pid {active}" not in stdout


def test_a_pid_is_reapable_when_presented_with_a_real_tty(tmp_path, live_pids):
    """Non-vacuity control for the absence assertion above.

    Same PID, same harness, given a real controlling tty instead of "?": it
    must now be reaped. Without this, "the daemon PID never appears in the
    output" would also pass if the script reaped nothing at all.
    """
    daemon, active, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            f"{active} pts/3  zellij",
            f"{daemon} pts/4  zellij",
        ],
        {"pts/3": 0, "pts/4": 600},
    )
    assert f"reaping zellij client pid {daemon}" in stdout


def test_two_zellij_clients_keep_exactly_the_least_idle_one(tmp_path, live_pids):
    """The behaviour actually wanted: one interactive client owns the terminal."""
    active, idle, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            f"{active} pts/7  zellij",
            f"{idle} pts/9  zellij",
        ],
        {"pts/7": 0, "pts/9": 600},
    )
    assert f"reaping zellij client pid {idle}" in stdout
    assert f"reaping zellij client pid {active}" not in stdout


def test_non_zellij_process_with_a_tty_is_ignored(tmp_path, live_pids):
    other, _active, _idle = live_pids
    stdout = run_reaper(
        tmp_path,
        [f"{other} pts/9  bash"],
        {"pts/9": 600},
    )
    assert str(other) not in stdout


def test_keep_env_var_raises_survivor_count(tmp_path, live_pids):
    first, second, third = live_pids
    stdout = run_reaper(
        tmp_path,
        [
            f"{first} pts/1  zellij",
            f"{second} pts/2  zellij",
            f"{third} pts/3  zellij",
        ],
        {"pts/1": 0, "pts/2": 100, "pts/3": 600},
        ZELLIJ_REAPER_KEEP="2",
    )
    assert f"reaping zellij client pid {third}" in stdout
    assert f"reaping zellij client pid {first}" not in stdout
    assert f"reaping zellij client pid {second}" not in stdout


def test_disabled_env_var_skips_entirely(tmp_path, live_pids):
    _active, idle, _ = live_pids
    stdout = run_reaper(
        tmp_path,
        [f"{idle} pts/9  zellij"],
        {"pts/9": 600},
        ZELLIJ_REAPER_ENABLED="0",
    )
    assert "disabled" in stdout
    assert str(idle) not in stdout


@pytest.mark.parametrize("keep", ["0", "-1", "two", "2 # me and bob", "99999999999999999999"])
def test_a_bad_keep_is_refused_and_closes_nothing(tmp_path, live_pids, keep):
    a, b, _ = live_pids
    stdout = run_reaper(tmp_path, [f"{a} pts/1  zellij", f"{b} pts/2  zellij"], {"pts/1": 0, "pts/2": 600},
                        expect=2, ZELLIJ_REAPER_KEEP=keep)
    assert "reaping" not in stdout
