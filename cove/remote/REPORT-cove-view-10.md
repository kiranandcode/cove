# cove-view-10: remote termlings on their own host, and in-place upgrades

Kiran wanted the Mac's remote termlings to show up on the Framework (vibux)
too, without stopping the running session, and with upgrades that don't
interrupt anything. All three parts work. They were tested on my own sessions
on vibux, with a counter program. `linux-10` (session `cove-511553060`) was
never signalled, dialled or restarted. Its daemon (pid 19591) and bridge
(19585) are the originals from 20:32:10.

![the Framework's board: a Mac termling as a covewm termling](REPORT-cove-view-10.png)

(A covewm render of the Framework's board, `niri msg cove '{"op":"screenshot"}'`.
The screen itself was on the lock screen, so `grim` saw only the lock. On the
right is `cv10 counter @ mac`, a session the Mac attached to, live, with its
crew. On the left is an ordinary local kitty termling.)

## What was built

**1. Several clients per daemon (protocol 3).** The daemon serves any number
of clients at once: the Mac's bridge and host-side viewers. Each client keeps
its own output position and its own input offsets (keyed by client id), so
everyone sees every byte and anyone can type. A fresh client gets a replay.
No client's disconnect ends the session. Cove-dir lines (notify, commands,
events, mail) go only to the newest non-viewer client, the Mac. Viewers never
take them.

- **Resize rule:** the pty takes the size of whichever client last resized
or typed. A viewer that only watches never resizes it. The Mac's termling
claims the size when it attaches fresh, or when it reattaches as the size's
owner. Typing in a window makes the program fit that window, the way tmux's
`latest` does. Both terminals see one byte stream, so the other one renders
wrapped until someone types there.
- `cove-remote view [SESSION]` (on the host) is a viewer in the current
terminal. With no name it shows a picker. It titles the terminal
`name @ mac` and filters out the program's own OSC 0/1/2 titles. It
reconnects at its byte when the daemon upgrades. It refuses old daemons
(see the shim, below), because they let only one client in at a time.
- The Mac client sends a **label** (its Cove name, and `closed` when the
termling closes), which goes to `label.json` and to viewers. Clients older
than this still work: the host takes the name from the mirrored `state.json`.
- `ls` gains a name column and the states `old` / `shimmed`. It no longer
dials sockets, because dialling an old daemon would kick its client.

**2. Showing them in Vibux.** `~/code/vibux-cove-player` turned out to be
the mpv fork (Cove Player) worktree, which can't host terminals. But covewm
already makes every kitty window a termling, so this is a small
`cove-remote windows` daemon. It opens a kitty window running `cove-remote
view SESSION` for every viewable session whose Mac termling is open. The
window is sized to the pty (`initial_window_width=Nc`) with class
`cove-remote`. The daemon gives the covewm termling the Mac's name and
mirrors the Mac's attention onto it (needs / idle). The window closes when
the Mac termling closes, and the viewer exits when the session ends. Closing
the window on the host hides it until the Mac reopens the termling. That
state is kept in `~/.cache/cove-remote/windows.json` and pruned when the
session goes. After a restart, the daemon finds its windows again from their
`view` processes, so it never opens duplicates.

- NixOS: `modules/cove-remote.nix` in the vibux repo, branch
`cove-remote-view`, commit `9d9d153`, worktree `~/code/vibux-cove-remote-view`
(it's the same repo as vibux-cove-player). It defines a **user service**,
`cove-remote-windows`, wanted by `graphical-session.target`. It runs
`~/.local/bin/cove-remote windows` with `KillMode=process` (restarting the
service doesn't close the windows) and `ConditionPathExists` on the binary.
The binary stays outside Nix, because the Mac installs and upgrades it.
`nix eval` of the unit is clean. It isn't deployed: it goes live on the
next `vibux-rebuild` after merging the branch. Until then, running
`~/.local/bin/cove-remote windows &` in a Framework terminal does the same.
(A persistent unit started from here was refused by the auto-mode
classifier, so testing used a temporary process, which is now stopped.)

**3. Transparent daemon restarts.** On SIGUSR2, a daemon first runs
`NEW version`. It refuses a binary that can't take a handoff, because there's
no way back after the exec. Then it parks its pty reader (a read deadline
kicks it out of `read`, and unread bytes stay in the pty). It writes the
ring and state (offsets, per-client input acks, size owner, meta, label) to
`handoff.json` / `handoff.ring`, clears `FD_CLOEXEC` on the pty and the
listening socket, and `exec`s itself. The pid is the same, so the program
stays its child, `info.json` stays valid, and the exit status still arrives.
Clients lose their connection and reconnect at their exact byte. The
listening socket queues them meanwhile.

- `cove-remote upgrade HOST` (Mac) runs `local-upgrade` on the host, which
signals every protocol-3 daemon and waits for each to confirm (the exe
changed and `status.json` was rewritten). `install-linux.sh` now ends with
`local-upgrade` plus `systemctl --user try-restart cove-remote-windows`.
- **Old daemons (like linux-10's)** don't handle SIGUSR2 (it would kill
them), so `upgrade` skips them and says so. Instead, `upgrade HOST --shim
SESSION` puts a **shim** in front. A shim is an ordinary protocol-3 daemon
whose output comes from the old daemon instead of a pty. It listens beside
the socket, hard-links the old socket to `sock.old`, and renames its own
over `sock`, so the path never goes missing (a missing path would make a
bridge start a new session). It then becomes the old daemon's only client
and replays all of its history. It holds off its own clients until that
replay reaches where the old daemon stood, so a resuming Mac finds its byte.
Input, resizes, `fPut` and `fKill` are forwarded upstream. The agent's
cove-dir lines are queued in `shim-out/` until the Mac takes them. The old
daemon and the program keep running untouched, and the attached Mac sees one
reconnect. A shim upgrades like any daemon: it re-execs and resumes upstream
at its head. `kill -TERM` the shim puts the old socket back.

Tests: `cove/remote/daemon_test.go` has real `serve` processes with real
socket clients, on the Mac and on vibux (cross-built, `COVE_REMOTE_TEST_BIN`):

- two clients, both typing, one leaving, a new viewer after both left
- the resize rule
- three in-place upgrades under a counter: no byte lost or repeated, same
program pid
- exit reaching every client
- the OSC title filter, byte by byte
- ring offsets and gaps
- the shim against the old binary (commit 639486316, `COVE_REMOTE_OLD_BIN`):
takeover, hook lines reach only the Mac, the shim upgrades, un-shim, the old
daemon survives

`go vet` is clean for darwin and linux.

## Measured (live, vibux, my sessions)

| what | result |
|---|---|
| Mac attach, counter, 3 in-place upgrades (one by `install-linux.sh` twice, one by `cove-remote upgrade vibux`) | Mac stream c=0..22513, then reattached c=36168..74357: no gap, no repeat |
| host view (kitty window on the Framework), same session | scrollback c=5293..25323 across two upgrades: no gap, no repeat |
| host viewer reconnect after an upgrade | same second as `resumed after upgrade`, at the exact byte (e.g. resume 146147 = from 146147) |
| Mac reconnect after an upgrade | 8 to 39 s, all of it ssh: `ssh vibux true` measured 6.1, 15.7 and 6.1 s tonight. The daemon side is the same few ms as the viewer's. Typing in that window is queued and resent, not lost. |
| old-binary daemon + Mac attach, `upgrade vibux --shim cv10-old` from the Mac | Mac resumed at its exact byte (163355) through the shim; a window opened on the Framework at once |
| shim session, takeover + 2 shim upgrades | Mac c=0..34827, host view c=4538..24568: no gap, no repeat; old daemon pid unchanged |
| typing on the Framework | reached the Mac's stream, directly and through a shim |
| Mac termling closed (SIGHUP to the client) | label `closed`, host window closed within the 1 s poll; session kept running |
| Mac reattached | window reopened |
| window closed on the host | stayed closed (dismissed) until the Mac closed and reopened |

## Limitations

- covewm draws the plate as `app · title`, so it reads `cove-remote · cv10
counter @ mac`. The `termling name` the daemon sets is what covewm's
notification cards use, but the drawn plate ignores it in the running build.
A kitty `--class kitty` would read `kitty · …` instead. Fixing this belongs
in covewm.
- Placement is covewm's default for new windows. The daemon does not try to
mirror the Mac's board position (the boards are different spaces).
- The status mirror is attention only (needs / idle), from the mirrored
`state.json`, which the Mac ships at most every 5 s.
- A shim doesn't upgrade the old daemon's own code. That runs until the
session ends, and only the shim in front of it upgrades. Bytes the old daemon
had read but not yet sent at the takeover instant would be lost (its sender
is fast, and none were lost in tests). Do it while the agent is quiet.
- Viewers that are already open keep their binary until their window closes.
They speak the same protocol, so that's fine.
- `view` has no detach key: closing the window detaches.
- `cove-remote upgrade HOST --shim S` also upgrades every other protocol-3
daemon on the host. That's harmless, but it is not scoped to S.
- The Mac Cove's own nameplate code is unchanged. Nothing on the Mac side
needed a Cove.gd reload. The Mac client binary was replaced by rename. Live
Mac clients keep their code until `kill -USR2`, and I did not signal any
(including linux-10's, pid 46175).

## linux-10: the upgrade, when the lead decides

linux-10's daemon predates protocol 3, so it can't re-exec. It can be
fronted, which makes it visible on the Framework and upgradable from then on:

```
cove/bin/cove-remote upgrade vibux --shim cove-511553060
```

Effect: the Claude process and the old daemon keep running untouched. The
Mac termling reconnects once, at its byte. Over tonight's ssh that showed
`⟳ vibux` for 6 to 40 s, with typing queued. Once the windows service runs,
a `linux-10 @ mac` window appears on the Framework. It's safe now, in the
sense that the identical old binary went through this with a live Mac attach
tonight. Choose a moment when the agent is idle, for the takeover-instant
caveat above. Undo:

```
ssh vibux 'kill -TERM $(jq .daemon ~/.cache/cove-remote/cove-511553060/shim.json)'
```

The socket then goes back to the old daemon, and the Mac reconnects to it as
before.

## Files

- `cove/remote/`: `server.go` (multi-client daemon), `handoff.go` (upgrade),
`shim.go`, `view.go`, `windows.go`, `proto.go` (fLabel, protoVersion 3,
`hello.viewer`), `client.go` (labels), `main.go` (`view`, `windows`,
`upgrade`, `local-upgrade`, `version`; `ls` changes), `procs_*.go`
(`procArgs`, `procExe`), `install-linux.sh`, `daemon_test.go`.
- Installed: `cove/bin/cove-remote` (Mac, by rename) and
vibux:`~/.local/bin/cove-remote` (sha256 9ae85c0e…).
- Skill: `~/.claude/skills/cove-remote/SKILL.md` (skills repo commit
9530de5, not pushed).
- vibux repo: branch `cove-remote-view`, commit 9d9d153, not pushed.
