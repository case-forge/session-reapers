"""scripts/mux-session-reaper.sh: candidate selection across multiplexers.

Safety-critical decisions, each with a non-vacuity control (a test that shows
"X is never reaped" must also show the same row IS reaped once the one thing
protecting it is changed):

* A daemon (tty "?") is never a candidate, for any multiplexer.
* A process younger than MUX_REAPER_MIN_AGE can neither win nor be reaped.
* tmux's client comm contains a space ("tmux: client"); it must still parse.
* Ranking is per multiplexer: a tmux client never evicts a zellij client.

The real script runs in dry-run against stubbed `ps` and `stat`. Live PIDs are
used because the script skips any candidate failing `kill -0`.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "mux-session-reaper.sh"


@pytest.fixture
def live_pids():
    procs = [subprocess.Popen(["sleep", "300"]) for _ in range(4)]
    yield [p.pid for p in procs]
    for p in procs:
        p.kill()
        p.wait()


def run_reaper(tmp_path, rows, idle_by_tty, **env):
    """rows: "pid tty etimes comm..." strings. idle_by_tty: {tty: idle_seconds}."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    ps = bindir / "ps"
    ps.write_text("#!/bin/sh\ncat <<'PSEOF'\n" + "\n".join(rows) + "\nPSEOF\n")
    ps.chmod(0o755)
    now = int(time.time())
    cases = "\n".join(f'  "/dev/{t}") echo {now - i} ;;' for t, i in idle_by_tty.items())
    stat = bindir / "stat"
    stat.write_text(f'#!/bin/sh\ncase "$3" in\n{cases}\n  *) exit 1 ;;\nesac\n')
    stat.chmod(0o755)
    child_env = dict(os.environ)
    child_env["PATH"] = f"{bindir}:{child_env['PATH']}"
    child_env["MUX_REAPER_DRY_RUN"] = "1"
    child_env.update({k: str(v) for k, v in env.items()})
    return subprocess.run(["bash", str(SCRIPT)], env=child_env, capture_output=True, text=True)


def reaped(r):
    return [int(l.split("pid ")[1].split()[0]) for l in r.stdout.splitlines() if "reaping" in l]


def test_keeps_least_idle_zellij_client_and_reaps_the_rest(tmp_path, live_pids):
    a, b, c, _ = live_pids
    rows = [f"{a} pts/1 900 zellij", f"{b} pts/2 900 zellij", f"{c} pts/3 900 zellij"]
    r = run_reaper(tmp_path, rows, {"pts/1": 500, "pts/2": 5, "pts/3": 200})
    assert r.returncode == 0, r.stderr
    assert sorted(reaped(r)) == sorted([a, c])


def test_tmux_client_with_a_space_in_its_name_is_recognised(tmp_path, live_pids):
    a, b, *_ = live_pids
    rows = [f"{a} pts/1 900 tmux: client", f"{b} pts/2 900 tmux: client"]
    r = run_reaper(tmp_path, rows, {"pts/1": 5, "pts/2": 400})
    assert reaped(r) == [b]


def test_daemons_without_a_tty_are_never_candidates_with_control(tmp_path, live_pids):
    a, b, c, d = live_pids
    rows = [f"{a} ? 900 zellij", f"{b} ? 900 tmux: server", f"{c} ? 900 screen",
            f"{d} pts/9 900 zellij"]
    r = run_reaper(tmp_path, rows, {"pts/9": 50}, MUX_REAPER_MUXES="zellij,tmux,screen")
    assert reaped(r) == []  # only one real client exists, and it survives
    # control: give the same pid a tty and it is now reapable
    rows2 = [f"{a} pts/8 900 zellij", f"{d} pts/9 900 zellij"]
    r2 = run_reaper(tmp_path, rows2, {"pts/8": 900, "pts/9": 50})
    assert reaped(r2) == [a]


def test_young_processes_neither_win_nor_get_reaped(tmp_path, live_pids):
    old, young, *_ = live_pids
    rows = [f"{old} pts/1 900 zellij", f"{young} pts/2 3 zellij"]
    # the young one is 0s idle: without the age floor it would win and evict `old`
    r = run_reaper(tmp_path, rows, {"pts/1": 100, "pts/2": 0}, MUX_REAPER_MIN_AGE=30)
    assert reaped(r) == []
    # control: with the floor off, the young 0s-idle process wins and `old` is reaped
    r2 = run_reaper(tmp_path, rows, {"pts/1": 100, "pts/2": 0}, MUX_REAPER_MIN_AGE=0)
    assert reaped(r2) == [old]


def test_ranking_is_per_multiplexer(tmp_path, live_pids):
    z, t, *_ = live_pids
    rows = [f"{z} pts/1 900 zellij", f"{t} pts/2 900 tmux: client"]
    r = run_reaper(tmp_path, rows, {"pts/1": 1000, "pts/2": 1})
    assert reaped(r) == []  # each is the only client of its own multiplexer


def test_keep_two_keeps_two(tmp_path, live_pids):
    a, b, c, _ = live_pids
    rows = [f"{a} pts/1 900 zellij", f"{b} pts/2 900 zellij", f"{c} pts/3 900 zellij"]
    r = run_reaper(tmp_path, rows, {"pts/1": 10, "pts/2": 20, "pts/3": 30}, MUX_REAPER_KEEP=2)
    assert reaped(r) == [c]


def test_only_configured_multiplexers_take_part(tmp_path, live_pids):
    a, b, *_ = live_pids
    rows = [f"{a} pts/1 900 tmux: client", f"{b} pts/2 900 tmux: client"]
    r = run_reaper(tmp_path, rows, {"pts/1": 5, "pts/2": 400}, MUX_REAPER_MUXES="zellij")
    assert reaped(r) == []


def test_short_lived_tmux_command_comm_is_ignored(tmp_path, live_pids):
    a, b, *_ = live_pids
    rows = [f"{a} pts/1 900 tmux: client", f"{b} pts/2 900 tmux"]
    r = run_reaper(tmp_path, rows, {"pts/1": 500, "pts/2": 0})
    assert reaped(r) == []


def test_unresolvable_tty_is_skipped_not_guessed(tmp_path, live_pids):
    a, b, *_ = live_pids
    rows = [f"{a} pts/1 900 zellij", f"{b} pts/77 900 zellij"]
    r = run_reaper(tmp_path, rows, {"pts/1": 500})  # pts/77 has no stat answer
    assert reaped(r) == []


def test_disabled_and_bad_config(tmp_path, live_pids):
    a, b, *_ = live_pids
    rows = [f"{a} pts/1 900 zellij", f"{b} pts/2 900 zellij"]
    idle = {"pts/1": 5, "pts/2": 500}
    assert reaped(run_reaper(tmp_path, rows, idle, MUX_REAPER_ENABLED=0)) == []
    assert run_reaper(tmp_path, rows, idle, MUX_REAPER_MUXES="zellij,wezterm").returncode == 2
    assert run_reaper(tmp_path, rows, idle, MUX_REAPER_KEEP=0).returncode == 2
    assert run_reaper(tmp_path, rows, idle, MUX_REAPER_MIN_AGE="soon").returncode == 2


def test_a_huge_keep_is_refused(tmp_path, live_pids):
    a, b, *_ = live_pids
    rows = [f"{a} pts/1 900 zellij", f"{b} pts/2 900 zellij"]
    assert run_reaper(tmp_path, rows, {"pts/1": 5, "pts/2": 500}, MUX_REAPER_KEEP="9" * 20).returncode == 2


def test_a_process_with_an_empty_name_does_not_stop_the_reaper(tmp_path, live_pids):
    a, b, c, _ = live_pids
    rows = [f"{c} pts/3 900 ", f"{a} pts/1 900 zellij", f"{b} pts/2 900 zellij"]
    r = run_reaper(tmp_path, rows, {"pts/1": 5, "pts/2": 500, "pts/3": 0})
    assert r.returncode == 0 and reaped(r) == [b]
