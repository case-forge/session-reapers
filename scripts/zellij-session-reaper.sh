#!/bin/bash
# Keeps only the single least-idle zellij *client* attachment on the whole
# box; kills the rest. Protocol-agnostic by construction: it never looks at
# how a client's tty was reached (ssh, mosh, raw console, an RDP-hosted
# terminal) -- only whether a process is the zellij daemon (never touched) or
# a client attached to a real controlling tty (a reap candidate). Design
# rationale: docs/design.md.
#
# Hard exclusion, non-negotiable: the zellij daemon (`zellij --server ...`)
# has no controlling tty -- `ps`'s tty= column renders "?" for it. Every
# pane's actual process lives under the daemon, not under whichever client is
# currently attached, so killing a *client* only closes that viewport --
# zellij itself and every pane keep running.
set -euo pipefail

# Off switch, same shape as mosh-session-reaper.sh's: ZELLIJ_REAPER_ENABLED=0
# disables reaping entirely, ZELLIJ_REAPER_KEEP=N raises the survivor count
# for a box with N legitimate concurrent attachments instead.
ENABLED="${ZELLIJ_REAPER_ENABLED:-1}"
if [ "$ENABLED" != "1" ]; then
    echo "$(date -Is) zellij-session-reaper disabled (ZELLIJ_REAPER_ENABLED=$ENABLED)"
    exit 0
fi

KEEP="${ZELLIJ_REAPER_KEEP:-1}"
# Refused, not guessed at: a KEEP of 0 or "2 # note" would close every client.
[[ "$KEEP" =~ ^[1-9][0-9]{0,3}$ ]] \
    || { echo "zellij-session-reaper: ZELLIJ_REAPER_KEEP must be a whole number from 1 to 9999, not '$KEEP'" >&2; exit 2; }
DRY_RUN="${ZELLIJ_REAPER_DRY_RUN:-0}"

now=$(date +%s)

# `=()` at declaration, not bare `declare -A` -- see mosh-session-reaper.sh's
# comment on the identical line for why: under `set -u`, a bash associative
# array that stays truly empty trips "unbound variable" on
# `${#tty_by_pid[@]}` below even though it was declared.
declare -A tty_by_pid=() idle_by_pid=()

# `ps`'s comm= column is the kernel's process name -- exactly "zellij" for
# both the daemon and every client, so this field alone can't tell them
# apart. tty= is what does: the daemon runs detached from any terminal, so it
# has no controlling tty and `ps` renders that field "?". That's not just a
# filter of convenience here, it *is* the hard exclusion -- a process with
# comm=="zellij" and tty=="?" never enters tty_by_pid, so it can never be
# ranked or killed by any path below. Any process whose comm isn't exactly
# "zellij" is invisible to this script.
while IFS= read -r line; do
    pid=$(awk '{print $1}' <<<"$line")
    tty=$(awk '{print $2}' <<<"$line")
    comm=$(awk '{print $3}' <<<"$line")
    [[ "$pid" =~ ^[0-9]+$ ]] || continue
    [ "$comm" = "zellij" ] || continue
    [ -n "$tty" ] && [ "$tty" != "?" ] || continue

    # Idle time is the controlling tty's own access time, same signal `w`/
    # `who -u` render as IDLE -- it moves on real keystroke/read activity,
    # not on output the daemon pushes to an inactive pane. A tty that
    # doesn't resolve to a real device is skipped rather than guessed at,
    # same fail-safe stance as mosh-session-reaper.sh's unparseable-source case.
    dev="/dev/$tty"
    atime=$(stat -c '%X' "$dev" 2>/dev/null) || continue
    idle=$(( now - atime ))
    [ "$idle" -ge 0 ] || idle=0

    tty_by_pid["$pid"]="$tty"
    idle_by_pid["$pid"]="$idle"
done < <(ps -eo pid=,tty=,comm=)

[ "${#tty_by_pid[@]}" -gt 0 ] || exit 0

# Rank every client least-idle first (pid descending as tiebreak, matching
# mosh-session-reaper.sh's own tiebreak), keep the KEEP newest.
declare -A survivors=()
ranked=$(for pid in "${!tty_by_pid[@]}"; do printf '%s %s\n' "${idle_by_pid[$pid]}" "$pid"; done \
    | sort -k1,1n -k2,2nr)
i=0
while IFS=' ' read -r _ pid; do
    i=$((i + 1))
    [ "$i" -le "$KEEP" ] && survivors["$pid"]=1
done <<<"$ranked"

for pid in "${!tty_by_pid[@]}"; do
    [ -z "${survivors[$pid]:-}" ] || continue
    kill -0 "$pid" 2>/dev/null || continue
    tty="${tty_by_pid[$pid]}"
    idle="${idle_by_pid[$pid]}"
    msg="$(date -Is) reaping zellij client pid $pid on $tty (idle ${idle}s; keeping $KEEP least-idle: ${!survivors[*]})"
    if [ "$DRY_RUN" = "1" ]; then
        echo "[dry-run] $msg"
    else
        echo "$msg" | systemd-cat -t zellij-session-reaper -p info
        kill "$pid"
    fi
done
