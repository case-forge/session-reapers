# Design notes

## Why the reapers do not use `who`

A login record names the login shell. An interactive shell ignores the signal
that should close it, so the login would stay open. Some systems, Ubuntu 26.04
among them, keep no record of ssh or mosh logins that `who` can read.

`mosh-session-reaper.sh` looks for terminal processes whose parent is `sshd` or
`mosh-server`, and closes the parent. The address comes from `SSH_CONNECTION`.
A console or desktop login has neither parent, so it is never a candidate.

`zellij-session-reaper.sh` and `mux-session-reaper.sh` list the client processes
themselves. How the terminal was reached does not matter to them. All of them
rank by how long the terminal has been idle.

## Why the daemon is safe

A multiplexer's daemon has no controlling terminal, and every pane runs under
the daemon rather than under a client. A process with no terminal never enters
the list of candidates, so closing a client closes that view and nothing else.

## Remote desktop

A remote desktop session does not run under sshd or mosh-server, so the
login reaper leaves it alone. A multiplexer client opened inside one has
a terminal and is ranked like any other.

## Why a timer

Zellij's plugin API can report session changes as they happen, which would
react faster. A plugin needs a WebAssembly build and runs inside the zellij
process it manages. A shell script on a five-minute timer is easier to read and
fails separately from zellij.
