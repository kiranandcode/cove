#!/usr/bin/env python3
"""Reconnect-storm test for cove-remote: N sessions to one host, kill the
network, restore it, and count the ssh handshakes and the time to recover.

    storm.py BIN [--sessions 40] [--down 20] [--latency-ms 60] [--label L]
             [--max-bridges 40] [--notify]

The host is this machine, played by a private sshd on loopback with stock
settings (MaxStartups 10:30:100, PerSourcePenalties on: what the MBP runs).
Clients reach it through a proxy that adds latency (so handshakes overlap as
they do over a real network) and that can "kill the network": every open
connection goes silent (its packets vanish, as after a Wi-Fi change) and new
ones are refused until it's restored. The remote side runs under its own HOME,
so nothing touches the real ~/.cache/cove-remote or the live Cove.

BIN is a cove-remote binary: the old one (one ssh per session) or the new one
(a link per host). --notify sends the link SIGUSR1 at the restore, as the OS
network-change event would (old binaries have no such event).

Prints one JSON line of results; the sshd log and client logs stay in the
work dir it names.
"""
import argparse, asyncio, inspect, json, os, shutil, signal, subprocess, sys, tempfile, threading, time

ap = argparse.ArgumentParser()
ap.add_argument("bin")
ap.add_argument("--sessions", type=int, default=40)
ap.add_argument("--down", type=float, default=20)
ap.add_argument("--latency-ms", type=float, default=60, help="one-way delay the proxy adds")
ap.add_argument("--label", default="")
ap.add_argument("--max-bridges", type=int, default=40)
ap.add_argument("--notify", action="store_true")
ap.add_argument("--timeout", type=float, default=300)
ap.add_argument("--keep", action="store_true")
args = ap.parse_args()

W = tempfile.mkdtemp(prefix="storm-", dir="/tmp")   # short: unix socket paths
BIN = os.path.abspath(args.bin)
SSHD_PORT, PROXY_PORT = 22000 + os.getpid() % 1000, 23000 + os.getpid() % 1000
CH, RH = os.path.join(W, "c"), os.path.join(W, "r")   # the Mac's HOME, the host's HOME
for d in (CH, RH, os.path.join(W, "bin"), os.path.join(CH, ".config", "cove-remote"), os.path.join(W, "cove", "remote")):
    os.makedirs(d, exist_ok=True)


def sh(*a, **kw):
    return subprocess.run(a, check=True, capture_output=True, text=True, **kw)


# --- the host: sshd on loopback ------------------------------------------------
sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", os.path.join(W, "hostkey"))
sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", os.path.join(W, "id"))
shutil.copy(os.path.join(W, "id.pub"), os.path.join(W, "authorized_keys"))
with open(os.path.join(W, "sshd_config"), "w") as f:
    f.write(f"""Port {SSHD_PORT}
ListenAddress 127.0.0.1
HostKey {W}/hostkey
AuthorizedKeysFile {W}/authorized_keys
PidFile {W}/sshd.pid
StrictModes no
UsePAM no
PasswordAuthentication no
KbdInteractiveAuthentication no
LogLevel VERBOSE
""")
sshd = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", os.path.join(W, "sshd_config")],
                        stderr=open(os.path.join(W, "sshd.log"), "w"))

# The remote cove-remote: the same binary, under the host's own HOME.
remote = os.path.join(W, "remote.sh")
with open(remote, "w") as f:
    f.write(f"#!/bin/sh\nHOME={RH} COVE_REMOTE_NO_CAFFEINATE=1 SHELL=/bin/sh exec {BIN} \"$@\"\n")
os.chmod(remote, 0o755)

# The Mac's ssh: to the proxy, with our key.
with open(os.path.join(W, "ssh_config"), "w") as f:
    f.write(f"""Host stormhost
  HostName 127.0.0.1
  Port {PROXY_PORT}
  User {os.environ.get('USER', 'nobody')}
  IdentityFile {W}/id
  IdentitiesOnly yes
  UserKnownHostsFile {W}/known_hosts
  StrictHostKeyChecking no
  ControlMaster no
  ControlPath none
""")
with open(os.path.join(W, "bin", "ssh"), "w") as f:
    f.write(f"#!/bin/sh\nexec /usr/bin/ssh -F {W}/ssh_config \"$@\"\n")
os.chmod(os.path.join(W, "bin", "ssh"), 0o755)
with open(os.path.join(CH, ".config", "cove-remote", "hosts"), "w") as f:
    f.write(f"stormhost max-bridges {args.max_bridges}\n")


# --- the network: a proxy with latency and an off switch -------------------------
class Net:
    def __init__(self):
        self.up = True
        self.conns = []          # (opened_at, record)
        self.server = None
        self.loop = None

net = Net()


async def pipe(reader, writer, rec, key):
    q = asyncio.Queue()

    async def deliver():
        while True:
            at, data = await q.get()
            if data is None:
                break
            d = at - time.monotonic()
            if d > 0:
                await asyncio.sleep(d)
            if rec["frozen"]:
                continue   # the packet vanished
            try:
                writer.write(data)
                await writer.drain()
            except Exception:
                break
        try:
            writer.close()
        except Exception:
            pass

    t = asyncio.ensure_future(deliver())
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            if rec["frozen"]:
                continue
            rec[key] += len(data)
            await q.put((time.monotonic() + args.latency_ms / 1000, data))
    except Exception:
        pass
    if rec["frozen"]:
        # A dead network carries no FIN either: hold until the other end gives up.
        while not reader.at_eof():
            await asyncio.sleep(1)
    await q.put((0, None))
    await t
    rec["closed"] = time.monotonic()


async def handle(cr, cw):
    rec = {"opened": time.monotonic(), "up": 0, "down": 0, "closed": None, "frozen": False, "refused": not net.up}
    net.conns.append(rec)
    if not net.up:   # no route: the connection fails at once
        cw.transport.abort()
        rec["closed"] = time.monotonic()
        return
    try:
        sr, sw = await asyncio.open_connection("127.0.0.1", SSHD_PORT)
    except Exception:
        cw.close()
        rec["closed"] = time.monotonic()
        return
    await asyncio.gather(pipe(cr, sw, rec, "up"), pipe(sr, cw, rec, "down"))


async def listen():
    net.server = await asyncio.start_server(handle, "127.0.0.1", PROXY_PORT, backlog=256)


def net_thread():
    net.loop = asyncio.new_event_loop()
    asyncio.set_event_loop(net.loop)
    net.loop.run_until_complete(listen())
    net.loop.run_forever()


threading.Thread(target=net_thread, daemon=True).start()


def call(fn):
    done = threading.Event()
    out = []

    def run():
        async def go():
            out.append(await fn() if inspect.iscoroutinefunction(fn) else fn())
            done.set()
        asyncio.ensure_future(go())
    net.loop.call_soon_threadsafe(run)
    done.wait()
    return out[0]


def kill_network():
    async def f():
        net.up = False
        for r in net.conns:
            r["frozen"] = True
    call(f)


def restore_network():
    async def f():
        net.up = True
    call(f)


time.sleep(0.5)
for _ in range(50):
    if subprocess.run(["ssh", "-F", f"{W}/ssh_config", "-o", "BatchMode=yes", "stormhost", "true"],
                      capture_output=True).returncode == 0:
        break
    time.sleep(0.2)
else:
    print("sshd/proxy never answered; see", W, file=sys.stderr)
    sys.exit(1)
net.conns.clear()

# --- the Mac: N attach sessions ------------------------------------------------------
env = dict(os.environ)
for k in list(env):
    if k.startswith("COVE") or k == "KITTY_COVE_DIR":
        del env[k]
env.update(HOME=CH, TMPDIR=CH, PATH=os.path.join(W, "bin") + ":" + env["PATH"], COVE_REMOTE_BIN=remote,
           KITTY_COVE_DIR=os.path.join(W, "cove"), TERM="dumb")
clients = []
for i in range(args.sessions):
    e = dict(env, COVE_SESSION=f"storm{i}")
    clients.append(subprocess.Popen(
        [BIN, "attach", "--predict", "off", "--session", f"storm{i}", "stormhost", "--",
         "while :; do date +%s; sleep 1; done"],
        env=e, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))


def states():
    out = []
    for i in range(args.sessions):
        try:
            with open(os.path.join(W, "cove", "remote", f"storm{i}.json")) as f:
                out.append(bool(json.load(f).get("connected")))
        except (OSError, ValueError):
            out.append(False)
    return out


def connected():
    return sum(states())


def sshd_log():
    with open(os.path.join(W, "sshd.log"), errors="replace") as f:
        return f.read()


def drops(log):
    """Connections sshd dropped for MaxStartups, rate-limited log lines included."""
    import re
    n = len(re.findall(r"drop connection #\d+ .* Maxstartups", log, re.I))
    return n + sum(int(m) for m in re.findall(r"additional (\d+) connections dropped", log))


def wait_all(deadline):
    while time.monotonic() < deadline:
        if connected() == args.sessions:
            return True
        time.sleep(0.1)
    return False


def cleanup():
    for c in clients:
        c.kill()
    subprocess.run(["pkill", "-f", W], capture_output=True)   # links, ssh
    import glob
    for p in glob.glob(os.path.join(RH, ".cache", "cove-remote", "*", "info.json")):
        try:
            info = json.load(open(p))
            os.killpg(info["pid"], signal.SIGKILL)
            os.kill(info["daemon"], signal.SIGKILL)
        except Exception:
            pass
    sshd.terminate()
    if not args.keep:
        shutil.rmtree(W, ignore_errors=True)


try:
    t0 = time.monotonic()
    if not wait_all(t0 + 120):
        print(json.dumps({"label": args.label, "error": "never all connected", "connected": connected(), "dir": W}))
        args.keep = True
        sys.exit(1)
    settle = time.monotonic() - t0
    initial = len(net.conns)
    startup_drops = drops(sshd_log())
    time.sleep(3)

    # Kill the network: every open connection goes silent (as when the Mac
    # changes networks and its old address is gone), and new ones are refused
    # until it's back after --down seconds. Each session must notice on its own
    # (or, with --notify, be told), then reconnect.
    log_mark = len(sshd_log())
    before = len(net.conns)
    t_kill = time.monotonic()
    kill_network()
    noticed_at = [None] * args.sessions
    back_at = [None] * args.sessions
    restored = None
    t_up = None
    deadline = t_kill + args.down + args.timeout
    while time.monotonic() < deadline:
        now = time.monotonic()
        if t_up is None and now - t_kill >= args.down:
            during = len(net.conns) - before
            restore_network()
            t_up = time.monotonic()
            if args.notify:
                subprocess.run(["pkill", "-USR1", "-f", f"{BIN} link"], capture_output=True)
        for k, up in enumerate(states()):
            if not up and noticed_at[k] is None:
                noticed_at[k] = now
            if up and noticed_at[k] is not None and back_at[k] is None:
                back_at[k] = now
        if t_up is not None and all(b is not None for b in back_at):
            break
        time.sleep(0.1)
    ok = all(b is not None for b in back_at)
    t_done = time.monotonic()
    after = net.conns[before:]
    hs = [r for r in after if r["opened"] >= t_up]
    attempts = len(after)
    log = sshd_log()[log_mark:]
    res = {
        "label": args.label, "bin": BIN, "sessions": args.sessions, "down_s": args.down,
        "latency_ms": args.latency_ms, "all_connected_first_s": round(settle, 2),
        "handshakes_initial": initial, "sshd_drops_initial": startup_drops,
        "last_noticed_after_kill_s": round(max(n for n in noticed_at if n) - t_kill, 2) if any(noticed_at) else None,
        "attempts_while_down": during,
        "recovered": ok,
        "recover_s": round(t_done - t_up, 2) if ok else None,
        "outage_s": round(t_done - t_kill, 2) if ok else None,
        "handshakes_after_restore": len(hs), "connections_tried_total": attempts,
        "handshakes_failed": sum(1 for r in hs if r["closed"] is not None and r["closed"] - r["opened"] < 10 and r["down"] < 4096),
        "sshd_drops_after_restore": drops(log),
        "sshd_penalty_refusals": log.lower().count("penalt"),
        "connected_at_end": connected(),
        "dir": W if args.keep else None,
    }
    print(json.dumps(res))
finally:
    cleanup()
