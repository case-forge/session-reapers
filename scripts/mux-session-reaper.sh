#!/bin/bash
# Keeps only the N least-idle *client* attachments of each terminal
# multiplexer on the box and detaches the rest. Works for any multiplexer
# whose attached clients are ordinary processes on a controlling tty and whose
# daemon has none: zellij and tmux (both checked against real ps output) and
# GNU screen (process shape checked, ranking not tested).
#
# Why it exists: a multiplexer session may stay clamped to the terminal size
# of a stale attachment left open on another device. Closing the stale client
# lets the current one snap back to its native size. This is a viewport
# cleanup, never a session kill: only the client process is signalled, so the
# multiplexer daemon and every pane keep running.
#
# Protocol-agnostic: it never asks how a client's tty was reached (ssh, mosh,
# console, RDP-hosted terminal). That is what separates it from
# mosh-session-reaper.sh, which works on login sessions. Use either or both.
#
# How a client is recognised. `ps` shows, per multiplexer:
#   zellij   client "zellij"        daemon "zellij"        (tty "?")
#   tmux     client "tmux: client"  daemon "tmux: server"  (tty "?")
#   screen   client "screen"        daemon "screen"        (tty "?")
# The daemon has no controlling tty, so a process with tty "?" can never
# enter the candidate map. That is the hard exclusion, enforced by
# construction rather than by a check that could be bypassed. The exception is
# `screen -D -m`, which keeps its daemon on the terminal it was started from:
# do not add screen to MUX_REAPER_MUXES on a box that uses it.
#
# Short-lived commands (`tmux list-sessions`, `zellij action ...`) also carry
# a tty and are 0s idle, so they would win the survivor slot from the human's
# real client. MUX_REAPER_MIN_AGE keeps any process younger than that many
# seconds out of the contest entirely: it can neither win nor be reaped.
#
# Ranking is per multiplexer, so a tmux client never evicts a zellij client.
set -euo pipefail

ENABLED="${MUX_REAPER_ENABLED:-1}"
if [ "$ENABLED" != "1" ]; then
    echo "$(date -Is) mux-session-reaper disabled (MUX_REAPER_ENABLED=$ENABLED)"
    exit 0
fi

KEEP="${MUX_REAPER_KEEP:-1}"
MUXES="${MUX_REAPER_MUXES:-zellij,tmux}"
MIN_AGE="${MUX_REAPER_MIN_AGE:-30}"
DRY_RUN="${MUX_REAPER_DRY_RUN:-0}"

[[ "$KEEP" =~ ^[1-9][0-9]{0,3}$ ]] || { echo "mux-session-reaper: MUX_REAPER_KEEP must be a whole number from 1 to 9999" >&2; exit 2; }
[[ "$MIN_AGE" =~ ^(0|[1-9][0-9]{0,8})$ ]] || { echo "mux-session-reaper: MUX_REAPER_MIN_AGE must be a number of seconds" >&2; exit 2; }

client_comm() {
    case "$1" in
        zellij) echo "zellij" ;;
        tmux) echo "tmux: client" ;;
        screen) echo "screen" ;;
        *) return 1 ;;
    esac
}

# Validate the configured list up front, so a typo is an error and not a
# reaper that silently watches nothing.
declare -A mux_by_comm=()
IFS=',' read -ra wanted <<<"$MUXES"
for m in "${wanted[@]}"; do
    comm=$(client_comm "$m") || { echo "mux-session-reaper: unknown multiplexer '$m' (zellij, tmux, screen)" >&2; exit 2; }
    mux_by_comm["$comm"]="$m"
done

now=$(date +%s)

declare -A tty_by_pid=() idle_by_pid=() mux_by_pid=() age_by_pid=()

# comm is the LAST field because "tmux: client" contains a space.
while read -r pid tty etimes comm; do
    [[ "$pid" =~ ^[0-9]+$ ]] || continue
    [[ "$etimes" =~ ^[0-9]+$ ]] || continue
    [ -n "$tty" ] && [ "$tty" != "?" ] || continue
    [ -n "$comm" ] && [ -n "${mux_by_comm[$comm]:-}" ] || continue

    # Idle = the controlling tty's access time, the signal `w` and `who -u`
    # render as IDLE. It moves on real keystrokes, not on output the daemon
    # pushes to an inactive pane. A tty that does not resolve is skipped.
    atime=$(stat -c '%X' "/dev/$tty" 2>/dev/null) || continue
    idle=$(( now - atime ))
    [ "$idle" -ge 0 ] || idle=0

    tty_by_pid["$pid"]="$tty"
    idle_by_pid["$pid"]="$idle"
    mux_by_pid["$pid"]="${mux_by_comm[$comm]}"
    age_by_pid["$pid"]="$etimes"
done < <(ps -eo pid=,tty=,etimes=,comm=)

[ "${#tty_by_pid[@]}" -gt 0 ] || exit 0

declare -A survivors=()
for m in "${wanted[@]}"; do
    ranked=$(for pid in "${!tty_by_pid[@]}"; do
        [ "${mux_by_pid[$pid]}" = "$m" ] || continue
        [ "${age_by_pid[$pid]}" -ge "$MIN_AGE" ] || continue
        printf '%s %s\n' "${idle_by_pid[$pid]}" "$pid"
    done | sort -k1,1n -k2,2nr)
    i=0
    while IFS=' ' read -r _ pid; do
        [ -n "$pid" ] || continue
        i=$((i + 1))
        [ "$i" -le "$KEEP" ] && survivors["$pid"]=1
    done <<<"$ranked"
done

for pid in "${!tty_by_pid[@]}"; do
    [ -z "${survivors[$pid]:-}" ] || continue
    [ "${age_by_pid[$pid]}" -ge "$MIN_AGE" ] || continue
    kill -0 "$pid" 2>/dev/null || continue
    msg="$(date -Is) reaping ${mux_by_pid[$pid]} client pid $pid on ${tty_by_pid[$pid]} (idle ${idle_by_pid[$pid]}s, age ${age_by_pid[$pid]}s; keeping $KEEP least-idle per multiplexer)"
    if [ "$DRY_RUN" = "1" ]; then
        echo "[dry-run] $msg"
    else
        echo "$msg" | systemd-cat -t mux-session-reaper -p info
        kill "$pid"
    fi
done
