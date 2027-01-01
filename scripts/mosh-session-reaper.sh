#!/bin/bash
# Keeps only the single least-idle remote session (mosh or plain SSH) on
# the whole box; kills the rest, regardless of source IP. Runs as root from
# mosh-session-reaper.timer.
#
# Scope is deliberately global, not per-source-IP: it is for a single-owner
# box (one person, several devices), and zellij (unlike tmux) doesn't resize
# a shared session to fit whichever client is actually being looked at -- it
# stays clamped to a stale attachment's terminal size until that attachment
# goes away. Reaping the old device's session is how the current one snaps
# back to its native size, so cross-device reaping is the wanted behaviour
# here, not a bug to guard against. An SSH tunnel held open from another
# device is a session like any other and can be reaped too. Local/console
# logins and loopback (127.0.0.1/::1) are never touched.
#
# Logins are found from the processes that hold them open, not from who(1).
# Login records name the login shell, and an interactive shell ignores the
# signal sent here; some systems keep no such records at all. Each remote
# login is a terminal process whose parent is sshd or mosh-server, and closing
# that parent closes the login. A console or desktop login has neither as a
# parent, so it can never be a candidate.
set -euo pipefail

# Off switch, for a box with more than one legitimate concurrent user: the
# single-owner assumption in the header comment does not hold there, and this
# reaper would kill a second person's real session, not just a stale
# attachment. MOSH_REAPER_KEEP raises the survivor count for a box with N
# known regular users instead of disabling reaping outright.
#
# Idle-timeout tools (autolog, PAM idle modules, TMOUT) are a different
# policy, and pam_limits' maxlogins rejects a new login rather than evicting
# an old one.
ENABLED="${MOSH_REAPER_ENABLED:-1}"
if [ "$ENABLED" != "1" ]; then
    echo "$(date -Is) mosh-session-reaper disabled (MOSH_REAPER_ENABLED=$ENABLED)"
    exit 0
fi

KEEP="${MOSH_REAPER_KEEP:-1}"
# Refused, not guessed at: with a KEEP of 0 or "2 # me and bob" no session
# would count as a survivor and every login would be closed. systemd passes a
# comment at the end of an EnvironmentFile line through as part of the value.
[[ "$KEEP" =~ ^[1-9][0-9]{0,3}$ ]] \
    || { echo "mosh-session-reaper: MOSH_REAPER_KEEP must be a whole number from 1 to 9999, not '$KEEP'" >&2; exit 2; }
DRY_RUN="${MOSH_REAPER_DRY_RUN:-0}"

# Which protocols take part in the contest. Sessions whose protocol is not
# listed are neither reaped nor counted towards KEEP -- they are invisible to
# this script. The default contests both.
#
# Set to "mosh" on a box that is simultaneously someone's interactive desktop
# and an automation target. A short-lived agent SSH connection is always 0s
# idle, so under "mosh,ssh" it wins the single survivor slot and evicts the
# human's real attachment.
# Restricting the contest to mosh leaves automation SSH entirely alone and
# makes the contest what it was always meant to be: which interactive client
# owns the terminal.
PROTOS="${MOSH_REAPER_PROTOS:-mosh,ssh}"
[[ "$PROTOS" =~ ^(mosh|ssh)(,(mosh|ssh))*$ ]] \
    || { echo "mosh-session-reaper: MOSH_REAPER_PROTOS must be mosh, ssh or mosh,ssh, not '$PROTOS'" >&2; exit 2; }

# A connection younger than this (seconds since ITS OWN process started, not
# idle time) can neither win the survivor slot nor be reaped -- it just sits
# out this tick. Default 0 preserves the original instant-decide behaviour
# everywhere; a box contesting both mosh and ssh together, where an
# automation SSH connection can appear at 0s idle (see PROTOS above),
# should raise this instead of restricting PROTOS to mosh-only.
#
# Why age, not a floor on idle: idle measures gaps in real typing/reading, so
# a genuinely active human session routinely shows nonzero idle between
# keystrokes -- protecting on "my own idle is low" would still lose to a
# fresh 0s-idle connection the moment the human pauses to read output. Age
# is a different axis: a short-lived automation command usually finishes and
# disconnects well inside a couple of minutes, so it has normally gone before
# it crosses this floor and becomes eligible to evict anyone. A human
# who just switched devices is briefly protected too (their new session
# can't win for the first MOSH_REAPER_MIN_AGE_TO_WIN seconds), but the old
# stale session was already eligible before they connected and gets reaped
# the moment the new one crosses the floor and out-ranks it on idle -- so
# the device-switch resize behaviour this reaper exists for (see the header
# comment) is delayed by at most this many seconds, not lost.
MIN_AGE_TO_WIN="${MOSH_REAPER_MIN_AGE_TO_WIN:-0}"
[[ "$MIN_AGE_TO_WIN" =~ ^(0|[1-9][0-9]{0,8})$ ]] \
    || { echo "mosh-session-reaper: MOSH_REAPER_MIN_AGE_TO_WIN must be a number of seconds, not '$MIN_AGE_TO_WIN'" >&2; exit 2; }

# How the survivor is chosen among the age-eligible sessions.
#   idle   (default) the least idle wins: whoever typed last keeps the box.
#   newest           the most recent login wins: signing in from another
#                    device ends the login left open on the first one, even
#                    if that one was used a moment ago. This is "one login at
#                    a time": a forgotten session on another machine cannot be
#                    picked up again. Only the login is closed; the zellij or
#                    tmux session behind it keeps running and the new login
#                    attaches to it.
# With "newest", set MOSH_REAPER_MIN_AGE_TO_WIN (120 is a good
# start) so a short automation connection never counts as the newest login.
RANK="${MOSH_REAPER_RANK:-idle}"
case "$RANK" in
    idle|newest) ;;
    *) echo "$(date -Is) mosh-session-reaper: MOSH_REAPER_RANK must be idle or newest, not '$RANK'" >&2; exit 2 ;;
esac

# The source is the client address in SSH_CONNECTION, which sshd sets for the
# login and mosh-server inherits. Anything that is not an IP address is skipped.
is_remote_ip() {
    local s="$1" colons
    [[ "$s" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] && return 0
    colons="${s//[^:]/}"
    [[ "$s" =~ ^[0-9a-fA-F:]+$ ]] && [ "${#colons}" -ge 2 ] && return 0
    return 1
}

# `=()` at declaration, not bare `declare -A`:
# under `set -u`, a bash associative array that stays truly empty (no key
# ever assigned -- the common case, since most 5-minute ticks find nobody
# connected) trips "unbound variable" on `${#tty_by_pid[@]}` below even
# though it was declared. Initializing with `=()` marks it set from the
# start, which this specific nounset+empty-array interaction needs.
declare -A tty_by_pid=() idle_by_pid=() ip_by_pid=() proto_by_pid=()

PROC="${MOSH_REAPER_PROC:-/proc}"   # changed only by the tests
now=$(date +%s)

# comm is the LAST field because a process name can contain spaces.
declare -A comm_of=() age_of=() parent_of=() tty_of=()
while read -r pid ppid tty etimes comm; do
    [[ "$pid" =~ ^[0-9]+$ && "$ppid" =~ ^[0-9]+$ && "$etimes" =~ ^[0-9]+$ ]] || continue
    comm_of["$pid"]="$comm"; age_of["$pid"]="$etimes"; parent_of["$pid"]="$ppid"; tty_of["$pid"]="$tty"
done < <(ps -eo pid=,ppid=,tty=,etimes=,comm=)

proto_of() {
    case "$1" in
        sshd|sshd-session) echo ssh ;;
        mosh-server) echo mosh ;;
    esac
}

declare -A age_by_pid=()
for child in "${!tty_of[@]}"; do
    tty="${tty_of[$child]}"
    [[ "$tty" == pts/* ]] || continue
    pid="${parent_of[$child]}"
    proto=$(proto_of "${comm_of[$pid]:-}")
    [ -n "$proto" ] || continue
    # sshd started by hand on a terminal has children there that are not logins.
    case "${comm_of[$child]}" in sshd|sshd-*) continue ;; esac
    case ",$PROTOS," in *",$proto,"*) ;; *) continue ;; esac

    ip=$(tr '\0' '\n' 2>/dev/null <"$PROC/$child/environ" | sed -n 's/^SSH_CONNECTION=\([^ ]*\) .*/\1/p') || continue
    is_remote_ip "$ip" || continue
    [ "$ip" != "127.0.0.1" ] && [ "$ip" != "::1" ] || continue

    # Idle = the terminal's access time, the signal `w` shows as IDLE.
    atime=$(stat -c '%X' "/dev/$tty" 2>/dev/null) || continue
    idle=$(( now - atime ))
    [ "$idle" -ge 0 ] || idle=0

    # Two terminals can share one ssh connection and so one PID. The
    # connection is as active as its most active terminal.
    if [ -n "${idle_by_pid[$pid]:-}" ] && [ "${idle_by_pid[$pid]}" -le "$idle" ]; then continue; fi
    tty_by_pid["$pid"]="$tty"
    idle_by_pid["$pid"]="$idle"
    ip_by_pid["$pid"]="$ip"
    proto_by_pid["$pid"]="$proto"
    age_by_pid["$pid"]="${age_of[$pid]}"
done

[ "${#tty_by_pid[@]}" -gt 0 ] || exit 0

# Rank every AGE-ELIGIBLE session least-idle first, or youngest first under
# MOSH_REAPER_RANK=newest (pid descending as
# tiebreak, matching the single-survivor version's own tiebreak), keep the
# KEEP newest. A pid younger than MIN_AGE_TO_WIN is left out of this ranking
# entirely -- it can't win a survivor slot yet, same reasoning as the kill
# loop below skipping it too.
declare -A survivors=()
ranked=$(for pid in "${!tty_by_pid[@]}"; do
    [ "${age_by_pid[$pid]:-0}" -ge "$MIN_AGE_TO_WIN" ] || continue
    if [ "$RANK" = "newest" ]; then
        printf '%s %s\n' "${age_by_pid[$pid]:-0}" "$pid"
    else
        printf '%s %s\n' "${idle_by_pid[$pid]}" "$pid"
    fi
done | sort -k1,1n -k2,2nr)
i=0
while IFS=' ' read -r _ pid; do
    [ -n "$pid" ] || continue
    i=$((i + 1))
    [ "$i" -le "$KEEP" ] && survivors["$pid"]=1
done <<<"$ranked"

for pid in "${!tty_by_pid[@]}"; do
    [ -z "${survivors[$pid]:-}" ] || continue
    [ "${age_by_pid[$pid]:-0}" -ge "$MIN_AGE_TO_WIN" ] || continue
    kill -0 "$pid" 2>/dev/null || continue
    tty="${tty_by_pid[$pid]}"
    idle="${idle_by_pid[$pid]}"
    proto="${proto_by_pid[$pid]}"
    ip="${ip_by_pid[$pid]}"
    age="${age_by_pid[$pid]:-0}"
    msg="$(date -Is) reaping $proto pid $pid on $tty from $ip (idle ${idle}s, age ${age}s; keeping $KEEP newest: ${!survivors[*]})"
    if [ "$DRY_RUN" = "1" ]; then
        echo "[dry-run] $msg"
    else
        echo "$msg" | systemd-cat -t mosh-session-reaper -p info
        kill "$pid"
    fi
done
