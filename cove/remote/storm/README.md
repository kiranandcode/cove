# Reconnect-storm test

`storm.py BIN` runs 40 cove-remote sessions against one host, kills the
network, restores it, and reports how many ssh handshakes reached the host's
sshd and how long it took until every session was connected again.

The host is this machine, played by a private `sshd` on loopback with stock
settings (MaxStartups 10:30:100, PerSourcePenalties on: the OpenSSH 10.3 the
MBP runs). Clients reach it through a proxy that adds one-way latency, so
handshakes overlap as they do over a real link. "Killing the network" makes
every open connection go silent (its packets vanish, no FIN or RST, as after
a Wi-Fi change) and refuses new ones; after `--down` seconds new connections
work again but the old ones stay dead, so each session has to notice and
reconnect, as on Kiran's laptop. The remote side runs under its own HOME, so
nothing touches the real `~/.cache/cove-remote` or the live Cove.

```
go build -o /tmp/new/cove-remote .                       # this branch
git archive <base> cove/remote | tar -x -C /tmp/oldsrc   # the old client
(cd /tmp/oldsrc/cove/remote && go build -o /tmp/old/cove-remote .)
python3 storm/storm.py /tmp/old/cove-remote --latency-ms 150 --down 2
python3 storm/storm.py /tmp/new/cove-remote --latency-ms 150 --down 2 [--notify]
```

`--notify` sends the link SIGUSR1 when the network comes back, which is what
the OS network-change event does (macOS routing socket / Linux netlink). The
old client has no such event, so its runs use timeouts only.

## Results (2026-12-08, on the MBP)

40 sessions, network down 2 s, then back; old = `c37cc9c56` (one ssh per
session, max-bridges 40), new = `cove-link` (one link per host).

| run | latency (one way) | handshakes after restore | sshd MaxStartups drops | outage (kill → all 40 back) | first connect, all 40 |
|---|---|---|---|---|---|
| old | 150 ms | 52 | 15 | 29.0 s | 8.4 s (3 drops) |
| old (again) | 150 ms | 52 | 10 | 28.0 s | 7.6 s (3 drops) |
| new | 150 ms | **1** | **0** | 19.0 s | 3.5 s |
| new (again) | 150 ms | **1** | **0** | 19.4 s | 3.3 s |
| new + network event | 150 ms | **1** | **0** | **9.1 s** | 3.3 s |
| old | 300 ms | 52 | 18 | 38.5 s | 12.0 s (3 drops) |
| new | 300 ms | **1** | **0** | 21.9 s | 6.0 s |
| new + network event | 300 ms | **1** | **0** | **12.2 s** | 6.0 s |

- Old: all 40 sessions notice the dead connections together (15 s of
  silence) and redial together; sshd's MaxStartups drops 10 to 18 of the
  handshakes, those retry, and 52 handshakes later everyone is back. Over a
  slower or lossier real link, or with more windows, the overlap is worse;
  that's the spiral that made the MBP unreachable.
- New: one handshake per host whatever the number of sessions. Without the
  OS event, the outage is the 15 s it takes to call a silent link dead plus
  one handshake; with it (the normal case on a real network change), the link
  probes at once and is back in a few seconds.
- Loopback sshd is faster than the real MBP under load, so these runs show
  the drops but not the full lockout; the handshake count is the number that
  matters, and it no longer grows with the number of windows.
