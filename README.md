# session-reapers

Host session hygiene for a single-owner box reached from several devices.
Reapers that each keep only the least-idle client attachment of their own kind
on the whole box and close the rest, regardless of which device or IP it came
from, plus the client and server setup that makes reaching the box easy.
A mosh/ssh login reaper and a multiplexer reaper (zellij, tmux, screen) run on
the box; `client/` and `server/` set up the machine you connect from and to.

- **`scripts/mosh-session-reaper.sh`** — contests `mosh`/`ssh` login
  sessions (found from the processes that hold them open). Never touches a local console or graphical login.
- **`scripts/zellij-session-reaper.sh`** — contests `zellij attach` client
  processes directly (via their controlling tty), independent of which
  protocol carried the connection. Never touches the zellij daemon itself or
  any pane running under it — only closes the stale viewport.

## Why two reapers, not one

They watch different things for a reason: a zellij session doesn't resize to
fit whichever client is actually being looked at, so a stale mosh/SSH
attachment left open on another device keeps a shared zellij session clamped
to that device's terminal size. `mosh-session-reaper.sh` fixes that at the
login-session layer; `zellij-session-reaper.sh` fixes the same problem at the
zellij-client layer for anyone attaching straight into an already-running
zellij session (e.g. over a plain SSH exec with no login session of its own).
Run either alone or both together. `mux-session-reaper.sh` does the zellij job
for tmux and screen too; use it or the zellij one, not both.

## Install

Each script is a standalone root-run oneshot, deployed to `/usr/local/sbin`
and driven by a systemd timer:

```sh
sudo install -o root -g root -m 0755 scripts/mosh-session-reaper.sh /usr/local/sbin/
sudo install -o root -g root -m 0755 scripts/mux-session-reaper.sh /usr/local/sbin/
sudo cp systemd/mosh-* systemd/mux-* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mosh-session-reaper.timer mux-session-reaper.timer
```

Closing starts within five minutes. To see first what would be closed, run each
script with its dry-run setting, which closes nothing:

```sh
sudo MOSH_REAPER_DRY_RUN=1 scripts/mosh-session-reaper.sh
sudo MUX_REAPER_DRY_RUN=1 scripts/mux-session-reaper.sh
```

To uninstall:

```sh
sudo systemctl disable --now mosh-session-reaper.timer mux-session-reaper.timer
sudo rm -f /etc/systemd/system/{mosh,mux}-session-reaper.{service,timer}
sudo rm -f /usr/local/sbin/{mosh,mux}-session-reaper.sh /etc/default/{mosh,mux}-session-reaper
sudo systemctl daemon-reload
```

If you used access mode, run `server/access-mode.sh open` before removing it.

## Configure

A bad value is refused and nothing is closed. Put comments on their own line:
systemd treats one at the end of a line as part of the value.


Each reaps by default once installed; the settings are for
narrowing or disabling reaping on a box that doesn't fit the single-owner
assumption below.

`/etc/default/mosh-session-reaper` (read via `EnvironmentFile=-`, so a
missing file is harmless):

- `MOSH_REAPER_ENABLED=0` — disable entirely.
- `MOSH_REAPER_KEEP=N` — raise the survivor count above 1 for a box with N
  legitimate concurrent users.
- `MOSH_REAPER_PROTOS=mosh` — restrict the contest to mosh only. One way to
  handle a box that is simultaneously a human's interactive desktop *and* an
  automation target: a short-lived agent SSH connection is always 0s idle
  and otherwise wins the survivor slot away from the human's real mosh
  attachment. See `MOSH_REAPER_MIN_AGE_TO_WIN` below for the alternative
  that lets both protocols contest together instead of excluding ssh.
- `MOSH_REAPER_MIN_AGE_TO_WIN=N` — a connection younger than `N` seconds
  (its own process age, not idle time) can neither win the survivor slot nor
  be reaped; it just sits out that tick. Fixes the same desktop-plus-
  automation-target problem as restricting `PROTOS` to mosh-only, without
  giving up ssh in the contest: a short-lived automation connection almost
  never stays open past a couple of minutes, so it's simply never old enough
  to compete. A human who just switched devices is briefly protected too,
  but the stale old session they left behind was already eligible and gets
  reaped the moment the new one clears the floor and out-ranks it on idle --
  so the device-switch resize behaviour (see "Why two reapers, not one") is
  delayed by at most `N` seconds, not lost. Default `0` (no change from the
  original instant-decide behaviour). Use this or `PROTOS=mosh`, not
  necessarily both.

- `MOSH_REAPER_RANK=newest` — the most recent login wins instead of the least
  idle one, so signing in from another device ends the login left open on the
  first. Set `MOSH_REAPER_MIN_AGE_TO_WIN` with it (120 is a good start), so a
  short automation connection never counts as the newest. Default `idle`.

`/etc/default/zellij-session-reaper` (same shape):

- `ZELLIJ_REAPER_ENABLED=0` — disable entirely.
- `ZELLIJ_REAPER_KEEP=N` — raise the survivor count for a box with N
  legitimate concurrent zellij attachments.

## Client setup (the machine you connect from)

`client/session-reapers-setup HOSTS_FILE` reads one `alias address user [port]`
line per host (see `client/hosts.example`), writes the ssh config entries, and
in key mode makes one ed25519 key, installs it on every host and can add a
`keychain` line so the passphrase is typed once per boot. After it, `ssh NAME`
and `mosh NAME` work.

- `--auth key` (default) or `--auth password`: password mode writes only the
  host entries; it makes and installs no key and changes no server setting.
- `--fido2`: an `ed25519-sk` key, resident on the token, PIN and touch required.
  Under WSL the token must be attached with `usbipd-win` first.
- `--dry-run` prints everything and writes nothing. An existing key is never
  overwritten; only the marked block of `~/.ssh/config` is ever rewritten.

The reapers themselves do not care how a session logged in: they look at
the processes that hold a login open, so password, key, FIDO2 and overlay-network logins are all counted alike.
Sessions with no source IP (a console, a graphical seat) are never touched.

## Access mode (the machine you connect to)

`server/access-mode.sh open|private|status|confirm`, as root.

- `open`: ssh and mosh answer on every address.
- `private [--iface tailscale0] [--cidr 100.64.0.0/10]`: ssh answers only on
  this machine's address on the private network. mosh binds to the address its
  ssh handshake used, so it follows with no firewall rule. Defaults suit
  Tailscale; any overlay works (WireGuard, ZeroTier, Nebula, Headscale).
- `--keys-only` also turns password logins off (do it only once a key works).
- `private` refuses unless the private address exists and sshd would listen on
  nothing else. It then arms a return to the earlier settings, by timer and at
  the next reboot, that only `confirm` cancels. Run `confirm` from a new
  session over the private address.

## Multiplexer reaper (zellij, tmux, screen)

`scripts/mux-session-reaper.sh` keeps the N least-idle clients of each
multiplexer and closes the rest. Only the client process is signalled; the
multiplexer daemon and every pane keep running. It does not care how the
client's tty was reached. Settings go in `/etc/default/mux-session-reaper`.

- `MUX_REAPER_MUXES=zellij,tmux` (default); `screen` can be added. A typo is an
  error, not a silent no-op.
- `MUX_REAPER_KEEP=N` clients kept per multiplexer; `MUX_REAPER_MIN_AGE=30`
  seconds a process must have lived to take part, which stops a short-lived
  `tmux list-sessions` from winning a survivor slot; `MUX_REAPER_ENABLED=0` off.
- Ranking is per multiplexer: a tmux client never evicts a zellij client.
- Daemons have no controlling tty, so they can never be candidates.
- Needs Linux with systemd (`systemd-cat`, timers), GNU `stat` and procps `ps`.
  `zellij-session-reaper.sh` is the older zellij-only version, kept for installs
  that already use it; do not enable both.

You may not need it for tmux: since 3.1 tmux sizes a session to the most
recently active client by default, which is the problem this solves for zellij.

## What to run where

Call the machine you sit at **A** and the machine you log in to **B** (the
"hub": the one that holds your sessions; a short alias such as `hub` is easy to
pick out of a hosts file).

| Step | On | Command |
|---|---|---|
| 1. Write the hosts file | A | copy `client/hosts.example`, one line per host |
| 2. Make the key, write ssh config, install the key | A | `client/session-reapers-setup HOSTS` (Windows: `client/session-reapers-setup.ps1 -HostsFile HOSTS`) |
| 3. Check key exchange | A | `... --check` (Windows: `-Check`) |
| 4. Install the reapers | B, as root | the commands under Install |
| 5. Optional: private-network only | B, as root | `server/access-mode.sh private`, then `confirm` from a new session |

The key and the addresses live on A and in the hosts file; nothing in this
repository stores an address or a key.

## Windows

Windows OpenSSH keeps two different key lists. For an ordinary user the server
reads `~\.ssh\authorized_keys`. For a member of the Administrators group it
reads `C:\ProgramData\ssh\administrators_authorized_keys` and ignores the
user file, and it refuses that file unless only Administrators and SYSTEM can
touch it. `session-reapers-setup.ps1 -InstallAdminKey KEY.pub` (elevated, on
the Windows machine) does both steps.

The `ssh-agent` service ships disabled. The script enables it when run
elevated and otherwise prints the one command to run. Keys added with
`ssh-add` there survive a reboot. WSL has its own `~/.ssh` and its own agent.
Windows has no native mosh client, so mosh runs inside WSL.

Windows' own `ssh.exe` (9.5 as tested) offers only `curve25519` key exchange,
so sessions from PowerShell are not post-quantum; OpenSSH inside WSL can be.

## FIDO2 keys (experimental)

`--fido2` / `-Fido2` makes an `ed25519-sk` key that is stored on the token, with
PIN and touch required. **The script's arguments are tested; a real token is
not.** To confirm one: make the key, log in, unplug the token, confirm login
fails. Needs OpenSSH 8.4 or later on both ends.

- Windows PowerShell with Windows' OpenSSH talks to the token directly.
- WSL cannot see a USB token unless it is attached with `usbipd-win`, which
  must be installed separately on Windows with admin rights. This project does
  not install it: it is a kernel-level USB driver, and installing one is the
  owner's decision. The script prints a notice instead.
- Apple's bundled OpenSSH has historically lacked security-key support; check
  `ssh -Q key | grep sk`, and use Homebrew's openssh if it is missing.

## Compatibility

| Piece | Checked on | Not tested |
|---|---|---|
| login reaper | real ssh and mosh logins on Ubuntu 24.04 and 26.04, in containers | other distros |
| multiplexer reapers | Ubuntu; tmux 3.6, zellij, screen process shapes | other distros; Alpine/BusyBox and macOS/BSD servers will not work (`ps -o etimes`, `systemd-cat`) |
| `client/session-reapers-setup` (bash) | Ubuntu | macOS (written for bash 3.2 and BSD sed; unrun) |
| `session-reapers-setup.ps1` | Windows PowerShell 5.1 and PowerShell 7: config and key install, with a stand-in for the server | agent enabling, `-InstallAdminKey` |
| `server/access-mode.sh` | Ubuntu 24.04 in a container with real systemd and sshd, service and socket-activated, with restarts | a real overlay network, other distros |
| FIDO2 | arguments only | a physical token |

## The single-owner assumption

Both reapers assume one person actually sits at the box interactively (with
several devices, not several people). On a box with more than one legitimate
concurrent user, either disable the relevant reaper or raise its `KEEP`
value — otherwise it will evict a second person's real session, not just a
stale attachment.

## Testing

```sh
python3 -m pytest tests/
```

The reaper tests run the real shipped script (not a reimplementation) against
stubbed commands on `PATH`, in dry-run, using real short-lived PIDs so
every "does this get reaped" assertion is checked against an actual process
rather than an invented one.

## Design notes

[docs/design.md](docs/design.md) explains why the multiplexer reapers list
processes instead of reading login records, and why they run on a timer.

## Licence

MIT. See [LICENSE](LICENSE). Copyright CaseForge.
