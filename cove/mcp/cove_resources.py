"""Read-only capacity probes. Never allocate a PTY to measure exhaustion."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def pty_usage():
    result = {"used": None, "limit": None, "source": "unavailable", "ts": time.time()}
    try:
        if sys.platform == "darwin":
            # XNU tty_ptmx.c creates ttysNNN on allocation and removes it on last close.
            result["used"] = sum(bool(re.fullmatch(r"ttys\d{3}", n)) for n in os.listdir("/dev"))
            result["source"] = "allocated /dev/ttysNNN nodes"
            proc = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.tty.ptmx_max"],
                                  capture_output=True, text=True, timeout=3, check=True)
            result["limit"] = int(proc.stdout.strip())
        elif sys.platform.startswith("linux"):
            result.update(used=int(Path("/proc/sys/kernel/pty/nr").read_text()),
                          limit=int(Path("/proc/sys/kernel/pty/max").read_text()), source="kernel.pty")
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        result["error"] = str(err)
    result["warning"] = bool(result["limit"] and result["used"] is not None
                             and result["used"] / result["limit"] >= .85)
    return result


def slot_usage(directory, kitty_pid, terminals):
    try:
        rec = json.loads((Path(directory) / "capacity.json").read_text())
        if str(rec["pid"]) == str(kitty_pid) and int(rec["limit"]) > 0:
            return dict(rec, source="running kitty")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    # A newly rebuilt legacy binary can have either 256 or 1024 slots. A limit
    # supplied by the operator is explicit; never infer it from edited source.
    limit = os.environ.get("COVE_SLOT_LIMIT", "")
    return {"used": sum(t.get("agent") not in {"page", "godot", "emacs"} for t in terminals),
            "limit": int(limit) if limit.isdigit() and int(limit) > 0 else None,
            "source": "operator COVE_SLOT_LIMIT" if limit else "unpublished by running kitty",
            "used_source": "board state estimate; native capacity publisher unavailable"}


def pty_error(usage):
    used, limit = usage.get("used"), usage.get("limit")
    count = f"{used if used is not None else '?'} of {limit if limit else '?'} in use"
    return f"out of ptys: {count}; close termlings (review_termlings) or raise kern.tty.ptmx_max"


def spawn_error(ptys, slots, error="", timed_out=False):
    if slots.get("limit") and slots["used"] >= slots["limit"]:
        return f"board full: {slots['used']} of {slots['limit']} slots; close termlings (review_termlings)"
    exhausted = (ptys.get("limit") and ptys.get("used") is not None
                 and ptys["used"] + 2 > ptys["limit"])
    enxio = bool(re.search(r"ENXIO|Errno 6|Device not configured|No such device or address", str(error), re.I))
    if exhausted or enxio or (timed_out and ptys.get("warning")):
        return pty_error(ptys)
    return None
