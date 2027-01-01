# session-reapers

Closes the terminal sessions you left open on your other devices.

If you reach one Linux machine from a desktop, a laptop and a phone, old connections pile up. An old one can also spoil the new one: zellij sizes a shared session to fit every screen attached to it, so a small laptop you forgot about squashes the view on your big monitor.

Every five minutes, session-reapers keeps the connection you used last and closes the rest. Your zellij, tmux or screen session, and everything running in it, carries on.

> [!WARNING]
> **It is made for one person with several devices.** If other people log in to the same machine, it will close their sessions too. Raise the `KEEP` settings to allow for them, or don't install it there.

## What it closes

| Script | Closes | Never touches |
| --- | --- | --- |
| `mosh-session-reaper.sh` | Old mosh and SSH logins | Logins at the machine itself, or over remote desktop |
| `mux-session-reaper.sh` | Old zellij, tmux and screen windows, including one open on the machine itself | The session behind the window, and its panes |

Use either one or both.

Anything you started in an old login outside zellij, tmux or screen normally ends with that login. So does an SSH tunnel it was holding open.

You may not need the second script for tmux. Since version 3.1, tmux sizes a session to the device you used last.

## Install

On the Linux machine you connect to:

```sh
git clone https://github.com/case-forge/session-reapers.git
cd session-reapers
```

See what would be closed first. This closes nothing:

```sh
sudo MOSH_REAPER_DRY_RUN=1 scripts/mosh-session-reaper.sh
sudo MUX_REAPER_DRY_RUN=1 scripts/mux-session-reaper.sh
```

If a script prints nothing, it found nothing to close. Then install both:

```sh
sudo install -o root -g root -m 0755 scripts/mosh-session-reaper.sh /usr/local/sbin/
sudo install -o root -g root -m 0755 scripts/mux-session-reaper.sh /usr/local/sbin/
sudo cp systemd/mosh-* systemd/mux-* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mosh-session-reaper.timer mux-session-reaper.timer
```

It needs systemd, GNU `stat` and the procps version of `ps`. It does not run on Alpine, macOS or BSD.

<details>
<summary>Uninstall</summary>

If you used [private mode](#allow-ssh-only-over-a-private-network), run `sudo server/access-mode.sh open` first.

```sh
sudo systemctl disable --now mosh-session-reaper.timer mux-session-reaper.timer
sudo rm -f /etc/systemd/system/{mosh,mux}-session-reaper.{service,timer}
sudo rm -f /usr/local/sbin/{mosh,mux}-session-reaper.sh /etc/default/{mosh,mux}-session-reaper
sudo systemctl daemon-reload
```
</details>

## Settings

It works without any. To change something, create the file and put one setting on each line, such as `MOSH_REAPER_KEEP=2`. Comments need a line of their own. If a value is wrong, the script stops and closes nothing.

**Logins**, in `/etc/default/mosh-session-reaper`:

| Setting | Default | What it does |
| --- | --- | --- |
| `MOSH_REAPER_KEEP` | `1` | How many logins to keep. |
| `MOSH_REAPER_RANK` | `idle` | `idle` keeps the login you typed in last. `newest` keeps the latest login, so connecting from another device closes the old one even if you were just using it. |
| `MOSH_REAPER_MIN_AGE_TO_WIN` | `0` | Ignores logins younger than this many seconds. |
| `MOSH_REAPER_PROTOS` | `mosh,ssh` | Set it to `mosh` or `ssh` to leave the other kind alone. |
| `MOSH_REAPER_ENABLED` | `1` | `0` turns it off. |

Set `MOSH_REAPER_MIN_AGE_TO_WIN=120` if you use `newest`, or if scripts also connect to the machine over SSH. Otherwise a script's connection could be kept instead of yours.

**zellij, tmux and screen**, in `/etc/default/mux-session-reaper`:

| Setting | Default | What it does |
| --- | --- | --- |
| `MUX_REAPER_MUXES` | `zellij,tmux` | Which programs to check. Add `screen` if you use it, unless you start it with `screen -D -m`. |
| `MUX_REAPER_KEEP` | `1` | How many windows to keep for each program. |
| `MUX_REAPER_MIN_AGE` | `30` | Ignores windows younger than this many seconds. |
| `MUX_REAPER_ENABLED` | `1` | `0` turns it off. |

Each program is counted separately, so a tmux window never closes a zellij one.

`zellij-session-reaper.sh` does the same job for zellij alone, with `ZELLIJ_REAPER_KEEP` and `ZELLIJ_REAPER_ENABLED` in `/etc/default/zellij-session-reaper`. Install that one or `mux-session-reaper.sh`, not both.

## Set up your other devices

The setup script lets you type `ssh hub` or `mosh hub` instead of an address. It makes an SSH key, installs it on each machine you list, and adds their names to your SSH config.

Run it on the device you connect from:

1. Copy `client/hosts.example` to a file called `hosts`. Put one machine on each line: name, address, user and, if it isn't 22, the port.

   ```
   hub   100.64.0.10   alice
   ```

2. Run the script. To see what it would do first, add `--dry-run` (`-DryRun` on Windows).

   ```sh
   client/session-reapers-setup hosts
   ```

   On Windows, in PowerShell:

   ```powershell
   client\session-reapers-setup.ps1 -HostsFile hosts
   ```

It never overwrites a key you already have. In `~/.ssh/config`, it changes only its own marked section.

| Linux and macOS | Windows | What it does |
| --- | --- | --- |
| `--auth password` | `-Auth password` | Adds the names only. No key is made. |
| `--keychain` | | Asks for your key's passphrase once per restart. Needs `keychain`. |
| `--fido2` | `-Fido2` | Makes a key that lives on a physical security key. |
| `--check` | `-Check` | Reports whether each connection uses post-quantum key exchange. Changes nothing. |

`client/session-reapers-setup --help` lists the rest.

### Windows

Windows has no mosh of its own, so run mosh inside WSL. WSL keeps its own SSH keys and config, so run the Linux script there as well.

To keep your key loaded between restarts, Windows needs its `ssh-agent` service, which is off by default. The script turns it on if you run PowerShell as administrator. Otherwise it prints the command to run.

If you connect **to** a Windows machine as an administrator, Windows ignores your usual `authorized_keys` file and reads a shared one instead. On that machine, run this in PowerShell as administrator:

```powershell
client\session-reapers-setup.ps1 -InstallAdminKey KEY.pub
```

The SSH that comes with Windows (version 9.5 when checked) has no post-quantum key exchange. The one inside WSL can have it.

### Physical security keys

You need OpenSSH 8.4 or later on both machines. Each login asks for a PIN and a touch of the key.

- **WSL** can't see a USB key until you attach it with `usbipd-win`, which you install on Windows yourself.
- **macOS** may come with an SSH that doesn't support security keys. If `ssh -Q key | grep sk` prints nothing, install `openssh` from Homebrew.

To check that it works, log in, unplug the key and try again. The second login should fail.

## Allow SSH only over a private network

If you use Tailscale, WireGuard or something similar, `server/access-mode.sh` can make SSH answer only on that network. mosh follows, because it uses the address SSH connected on.

On the machine you connect to:

```sh
sudo server/access-mode.sh private
```

Within two minutes, open a **new** connection over the private network and run:

```sh
sudo server/access-mode.sh confirm
```

If you don't confirm, your earlier settings come back after two minutes, or at the next restart if that is sooner. A mistake can't lock you out for good.

| Command | What it does |
| --- | --- |
| `status` | Shows the current mode. |
| `open` | Answers on every address again. |
| `private --iface NAME --cidr RANGE` | Uses a network other than Tailscale. |
| `private --keys-only` | Also turns off password logins. Check that your key works first. |

## What has been tested

| Part | Tested on | Not tested |
| --- | --- | --- |
| Login reaper | Real SSH and mosh logins on Ubuntu 24.04 and 26.04, in containers | Other distributions |
| zellij, tmux and screen reapers | Ubuntu | Other distributions |
| Setup script for Linux and macOS | Ubuntu | macOS |
| Setup script for Windows | PowerShell 5.1 and 7, with a stand-in for the server | Turning on `ssh-agent`, `-InstallAdminKey` |
| Private mode | Ubuntu 24.04 in a container, including restarts | A real private network, other distributions |
| Security keys | The commands the script runs | A physical key |

To run the tests, use `python3 -m pytest tests/`.

[docs/design.md](docs/design.md) explains how the scripts find old sessions.

## Licence

MIT. See [LICENSE](LICENSE). Copyright CaseForge.
