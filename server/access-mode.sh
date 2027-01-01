#!/bin/bash
# access-mode.sh -- run as root on the machine you connect TO.
#
#   access-mode.sh status
#   access-mode.sh open    [--keys-only]
#   access-mode.sh private [--iface tailscale0] [--cidr 100.64.0.0/10]
#                          [--keys-only] [--rollback-seconds 120]
#   access-mode.sh confirm
#   access-mode.sh rollback     (what the timer and the boot unit run)
#
# open     ssh (and so mosh) answers on every address, public included.
# private  ssh answers only on this machine's address on the private network
#          interface. mosh-server binds to the address its ssh handshake came
#          in on, so mosh follows ssh and needs no firewall rule of its own.
#          Works with any overlay (Tailscale, WireGuard, ZeroTier, Nebula): the
#          defaults are Tailscale's interface name and address range.
# --keys-only  also sets PasswordAuthentication/KbdInteractiveAuthentication no.
#
# Switching to private from a public connection is the classic lockout. So
# `private` refuses unless the private address exists, checks what sshd would
# really listen on, and then arms two ways back to the settings that were in
# force before: a timer, and a unit that runs at the next boot. Only `confirm`
# cancels them -- run it from a NEW session over the private address. Any
# failure on the way restores the earlier settings at once.
#
# The drop-in is named 00-* because sshd keeps the FIRST value it reads and
# cloud images ship 50-cloud-init.conf with PasswordAuthentication yes.
set -euo pipefail

SSHD_DROPIN_DIR="${SR_SSHD_DROPIN_DIR:-/etc/ssh/sshd_config.d}"
UNIT_DIR="${SR_UNIT_DIR:-/etc/systemd/system}"
STATE_DIR="${SR_STATE_DIR:-/var/lib/session-reapers}"
PENDING="$STATE_DIR/pending"
PREVIOUS="$STATE_DIR/previous"
ROLLBACK_UNIT="session-reapers-rollback"
BOOT_UNIT="session-reapers-boot-rollback.service"
MANAGED="# managed by session-reapers access-mode.sh"
SELF="$(readlink -f "$0")"

die() { echo "access-mode: $*" >&2; exit 1; }

MODE="${1:-}"
[ -n "$MODE" ] || die "usage: access-mode.sh status|open|private|confirm|rollback"
shift

IFACE="tailscale0"
CIDR="100.64.0.0/10"
KEYS_ONLY=0
ROLLBACK_SECS=120
while [ $# -gt 0 ]; do
    case "$1" in
        --iface) [ $# -ge 2 ] || die "--iface needs a value"; IFACE="$2"; shift 2 ;;
        --cidr) [ $# -ge 2 ] || die "--cidr needs a value"; CIDR="$2"; shift 2 ;;
        --keys-only) KEYS_ONLY=1; shift ;;
        --rollback-seconds) [ $# -ge 2 ] || die "needs a value"; ROLLBACK_SECS="$2"; shift 2 ;;
        *) die "unknown option: $1" ;;
    esac
done
[[ "$IFACE" =~ ^[A-Za-z0-9._-]+$ ]] || die "bad --iface"
[[ "$ROLLBACK_SECS" =~ ^[1-9][0-9]{1,5}$ ]] && [ "$ROLLBACK_SECS" -ge 30 ] \
    || die "--rollback-seconds must be a whole number, 30 or more"

ip_to_int() {
    local a b c d
    IFS=. read -r a b c d <<<"$1"
    echo $(( (a << 24) + (b << 16) + (c << 8) + d ))
}

in_cidr() {
    local ip="$1" net="${2%/*}" bits="${2#*/}" mask
    [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
    [[ "$net" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
    [[ "$bits" =~ ^[0-9]{1,2}$ ]] && [ "$bits" -le 32 ] || return 1
    mask=$(( bits == 0 ? 0 : (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF ))
    [ $(( $(ip_to_int "$ip") & mask )) -eq $(( $(ip_to_int "$net") & mask )) ]
}

private_address() {
    local addr
    while read -r addr; do
        if in_cidr "$addr" "$CIDR"; then echo "$addr"; return 0; fi
    done < <(ip -4 -o addr show dev "$IFACE" 2>/dev/null | awk '{print $4}' | cut -d/ -f1)
    return 1
}

if systemctl cat ssh.service >/dev/null 2>&1; then SERVICE=ssh; else SERVICE=sshd; fi

DROPIN="$SSHD_DROPIN_DIR/00-session-reapers.conf"
SOCKET_DROPIN="$UNIT_DIR/ssh.socket.d/00-session-reapers.conf"
SERVICE_DROPIN="$UNIT_DIR/$SERVICE.service.d/00-session-reapers.conf"

# Enabled or already ours counts as well as active: a socket that has FAILED is
# exactly the one a rollback has to bring back.
USE_SOCKET=0
if systemctl is-active --quiet ssh.socket 2>/dev/null \
    || systemctl is-enabled --quiet ssh.socket 2>/dev/null \
    || [ -f "$SOCKET_DROPIN" ]; then
    USE_SOCKET=1
fi

# Make the files on disk take effect. Open sessions survive: ssh.service uses
# KillMode=process, so only the listener is replaced.
apply() {
    systemctl daemon-reload || return 1
    if [ "$USE_SOCKET" = 1 ]; then
        # The running service holds the old listening socket, so both must stop.
        systemctl stop ssh.socket "$SERVICE.service" || true
        systemctl start ssh.socket
    else
        systemctl reload-or-restart "$SERVICE.service"
    fi
}

# For the way back, where having some listener matters more than which one.
apply_or_start() { apply || systemctl restart "$SERVICE.service"; }

save_one() { if [ -f "$1" ]; then cp -p "$1" "$PREVIOUS/$2"; fi; }
restore_one() {
    if [ -f "$PREVIOUS/$2" ]; then
        mkdir -p "$(dirname "$1")"
        cp -p "$PREVIOUS/$2" "$1"
    else
        rm -f "$1"
    fi
}
save_previous() {
    rm -rf "$PREVIOUS"
    mkdir -p "$PREVIOUS"
    save_one "$DROPIN" sshd
    save_one "$SOCKET_DROPIN" socket
    save_one "$SERVICE_DROPIN" service
}
restore_previous() {
    restore_one "$DROPIN" sshd
    restore_one "$SOCKET_DROPIN" socket
    restore_one "$SERVICE_DROPIN" service
}

disarm() {
    systemctl stop "$ROLLBACK_UNIT.timer" 2>/dev/null || true
    rm -f "$PENDING"
    systemctl disable "$BOOT_UNIT" >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/$BOOT_UNIT"
}

arm() {
    mkdir -p "$STATE_DIR" "$UNIT_DIR"
    # A root-owned copy, so the way back does not depend on a checkout that may
    # be moved, deleted or edited by someone else in the meantime.
    [ "$SELF" -ef "$STATE_DIR/access-mode.sh" ] || install -m 0755 "$SELF" "$STATE_DIR/access-mode.sh"
    cat >"$UNIT_DIR/$BOOT_UNIT" <<EOF
$MANAGED
[Unit]
Description=Undo a session-reapers private mode that was never confirmed
ConditionPathExists=$PENDING
RequiresMountsFor=$STATE_DIR
After=ssh.service sshd.service ssh.socket

[Service]
Type=oneshot
ExecStart=/bin/bash $STATE_DIR/access-mode.sh rollback

[Install]
WantedBy=multi-user.target
EOF
    touch "$PENDING"
    systemctl daemon-reload
    systemctl enable "$BOOT_UNIT" >/dev/null 2>&1
    # Leftovers of an earlier run would make systemd-run refuse the name.
    systemctl stop "$ROLLBACK_UNIT.timer" 2>/dev/null || true
    systemctl reset-failed "$ROLLBACK_UNIT.timer" "$ROLLBACK_UNIT.service" 2>/dev/null || true
    # systemd may otherwise run a timer up to a minute late.
    systemd-run --on-active="${ROLLBACK_SECS}s" --timer-property=AccuracySec=1s --unit="$ROLLBACK_UNIT" \
        --description="session-reapers automatic return to the earlier ssh settings" \
        /bin/bash "$STATE_DIR/access-mode.sh" rollback
}

FINISHED=0
LISTENER_TOUCHED=0
undo_unless_finished() {
    local rc=$?
    trap - EXIT
    [ "$FINISHED" = 0 ] || exit "$rc"
    set +e
    restore_previous
    disarm
    if [ "$LISTENER_TOUCHED" = 1 ]; then apply_or_start; fi
    echo "access-mode: the earlier ssh settings are back in place" >&2
    [ "$rc" -ne 0 ] || rc=1
    exit "$rc"
}

write_password_lines() {
    echo "PasswordAuthentication no"
    echo "KbdInteractiveAuthentication no"
}

# One change at a time: the rollback timer may fire while a command is running.
case "$MODE" in
open|private|confirm|rollback)
    mkdir -p "$STATE_DIR"
    exec 9>"$STATE_DIR/lock"
    flock -w 60 9 || die "another access-mode.sh is still running"
    ;;
esac

case "$MODE" in
status)
    if [ -f "$PENDING" ]; then echo "NOT CONFIRMED: this will be undone by the timer or the next reboot"; fi
    if [ -f "$DROPIN" ]; then echo "session-reapers drop-in present:"; cat "$DROPIN"
    else echo "open (no session-reapers drop-in)"; fi
    ;;
open)
    rm -f "$DROPIN" "$SOCKET_DROPIN" "$SERVICE_DROPIN"
    if [ "$KEYS_ONLY" = 1 ]; then
        mkdir -p "$SSHD_DROPIN_DIR"
        { echo "$MANAGED"; write_password_lines; } >"$DROPIN"
    fi
    disarm
    apply_or_start
    echo "mode: open"
    ;;
private)
    ADDR=$(private_address) || die "no address in $CIDR on $IFACE; is the private network up? nothing changed"
    # Trying again before confirming must not make the unconfirmed settings the
    # ones to go back to.
    if [ -f "$PENDING" ]; then LISTENER_TOUCHED=1; else save_previous; fi
    trap undo_unless_finished EXIT
    mkdir -p "$SSHD_DROPIN_DIR"
    {
        echo "$MANAGED"
        echo "ListenAddress $ADDR"
        if [ "$KEYS_ONLY" = 1 ]; then write_password_lines; fi
    } >"$DROPIN"
    # sshd will not check a config without this folder, which a socket-activated
    # ssh only has while somebody is connected.
    if [ ! -d /run/sshd ]; then mkdir -m 0755 /run/sshd 2>/dev/null || true; fi
    sshd -t || die "sshd rejected the config"
    # ListenAddress lines add up, so one elsewhere in the config would keep ssh
    # public. Ask sshd what it would really do.
    LISTENERS=$(sshd -T -C user=root,host=localhost,addr=127.0.0.1 | awk '$1 == "listenaddress" { print $2 }')
    [ -n "$LISTENERS" ] || die "could not read the listen addresses from sshd -T"
    OTHERS=$(grep -vE "^${ADDR//./\\.}:[0-9]+$" <<<"$LISTENERS" || true)
    [ -z "$OTHERS" ] || die "ssh would still answer on ${OTHERS//$'\n'/, }; remove the other ListenAddress lines first"
    if [ "$USE_SOCKET" = 1 ]; then
        mkdir -p "$(dirname "$SOCKET_DROPIN")"
        {
            echo "$MANAGED"
            echo "[Socket]"
            echo "ListenStream="
            while read -r l; do echo "ListenStream=$l"; done <<<"$LISTENERS"
            # Lets the socket open at boot before the private network is up.
            echo "FreeBind=yes"
        } >"$SOCKET_DROPIN"
    else
        # sshd exits if its address does not exist yet, and distributions tell
        # systemd not to retry. At boot the private network may come up later.
        mkdir -p "$(dirname "$SERVICE_DROPIN")"
        cat >"$SERVICE_DROPIN" <<EOF
$MANAGED
[Unit]
StartLimitIntervalSec=0

[Service]
Restart=always
RestartSec=5
RestartPreventExitStatus=
EOF
    fi
    # Armed BEFORE the listener changes, so a lost session cannot strand the
    # machine on a listener nobody can reach.
    arm
    LISTENER_TOUCHED=1
    apply
    if [ "$USE_SOCKET" = 1 ]; then
        OTHERS=$(systemctl show -p Listen --value ssh.socket | grep -v "^$ADDR:" | grep . || true)
        [ -z "$OTHERS" ] || die "ssh.socket still listens on ${OTHERS//$'\n'/, }"
    fi
    FINISHED=1
    echo "mode: private ($ADDR on $IFACE)"
    echo "From a NEW session over $ADDR, run: access-mode.sh confirm"
    echo "within ${ROLLBACK_SECS}s, or this machine returns to its earlier ssh settings."
    ;;
confirm)
    [ -f "$PENDING" ] || die "nothing to confirm: private mode was not started, or has already been undone"
    disarm
    rm -rf "$PREVIOUS"
    echo "confirmed: rollback cancelled"
    ;;
rollback)
    [ -f "$PENDING" ] || { echo "nothing to roll back"; exit 0; }
    restore_previous
    disarm
    apply_or_start
    echo "rolled back to the earlier ssh settings"
    ;;
*)
    die "unknown mode: $MODE (status|open|private|confirm|rollback)"
    ;;
esac
