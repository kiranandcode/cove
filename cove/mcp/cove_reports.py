"""Deliver new Cove reports to idle Claude parents and confirm transcript receipt.

Mail remains the durable source for children()/wait(). This pump also observes
new entries from already-running MCP servers, which do not yet emit report IDs.
It never requires all siblings to stop and never types into a nonempty prompt.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time

import cove_mcp as cm
from cove_review import atomic_json, identity_matches, load, windows


SESSION = re.compile(r"cove-\d+\Z")


def report_key(parent, index, report):
    explicit = report.get("report_id", "")
    if re.fullmatch(r"[a-f0-9]{32}", explicit):
        return explicit
    payload = json.dumps([parent, index, report], sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()[:32]


def empty_prompt(screen):
    rows = screen.splitlines()
    if any("esc to interrupt" in r.lower() or "Do you want" in r or re.search(r"\S…\s*\(", r) for r in rows):
        return False
    prompts = [i for i, row in enumerate(rows) if row.strip().startswith("❯")]
    if not prompts:
        return False
    i = prompts[-1]
    return i > 0 and rows[i].strip() == "❯" and rows[i - 1].strip().startswith("─")


def claude_session(parent):
    """Resolve the interactive Claude process under this exact abduco session."""
    _, descendants = cm._pids_of_session(parent)
    matches = []
    for pid in descendants:
        try:   # first JSON value only: Claude rewrites this file without truncating it
            info = json.JSONDecoder().raw_decode((Path.home() / ".claude/sessions" / f"{pid}.json").read_text().lstrip())[0]
        except (OSError, ValueError):
            info = {}
        if info.get("pid") == pid and info.get("kind", "interactive") == "interactive" and info.get("sessionId"):
            matches.append(info)
    if len(matches) != 1:
        return None
    info = matches[0]
    sid = info["sessionId"]
    if not re.fullmatch(r"[a-fA-F0-9-]+", sid):
        return None
    project = re.sub(r"[^a-zA-Z0-9]", "-", info.get("cwd", ""))
    transcript = Path.home() / ".claude/projects" / project / (sid + ".jsonl")
    if not transcript.exists():
        candidates = list((Path.home() / ".claude/projects").glob("*/" + sid + ".jsonl"))
        if len(candidates) != 1:
            return None
        transcript = candidates[0]
    return dict(info, transcript=str(transcript))


def confirmed(transcript, marker):
    """Only an actual user text record acknowledges delivery, not a tool result."""
    try:
        with open(transcript, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 2 * 1024 * 1024))
            lines = stream.read().decode(errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        message = rec.get("message", {})
        if rec.get("type") != "user" or message.get("role") != "user":
            continue
        content = message.get("content", "")
        texts = [content] if isinstance(content, str) else [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        for text in texts:
            # Claude wraps long bracketed pastes in its transcript. This is
            # still an actual user message, not an unsubmitted input buffer.
            text = re.sub(r'^\s*<pasted_content(?:\s+id="[^"]+")?>\s*', "", text, count=1)
            if text.lstrip().startswith(marker):
                return True
    return False


def discover(directory):
    delivery = directory / "report-delivery"
    for path in sorted((directory / "mail").glob("*.jsonl")):
        parent = path.stem
        if not SESSION.fullmatch(parent):
            continue
        reports = cm._mail(parent)
        cursor_path = delivery / (parent + ".cursor.json")
        cursor = load(cursor_path)
        if cursor is None:
            # Old mailbox history remains readable with children()/wait(). Do
            # not dump months of historical reports into every idle agent.
            start = next((i for i, report in enumerate(reports) if report.get("report_id")), len(reports))
        else:
            start = min(cursor.get("next", 0), len(reports))
        for index in range(start, len(reports)):
            report = reports[index]
            key = report_key(parent, index, report)
            receipt = delivery / (key + ".json")
            if not receipt.exists():
                atomic_json(receipt, {"report_id": key, "parent": parent, "report": report,
                                      "status": "queued", "queued_at": time.time()})
        atomic_json(cursor_path, {"next": len(reports)})


def deliver(path):
    receipt = load(path, {})
    if receipt.get("status") not in {"queued", "submitted"}:
        return
    marker = "[cove report " + receipt["report_id"] + "]"
    if receipt.get("transcript") and confirmed(receipt["transcript"], marker):
        receipt.update(status="delivered", delivered_at=time.time())
        atomic_json(path, receipt)
        return
    if receipt["status"] == "submitted":
        # Never paste twice after an uncertain send. A later pass can still
        # confirm a delayed transcript write; retain the receipt for diagnosis.
        return
    parent = receipt["parent"]
    info = claude_session(parent)
    if not info or info.get("status") != "idle":
        return
    term = next((t for t in cm._terms() if t.get("session") == parent), None)
    if not term:
        return
    window = windows(cm).get(term.get("pane_id"), {})
    # get-text screen follows the user's scroll position. Read the underlying
    # live buffer tail so historical output cannot hide or fake an empty prompt.
    if not identity_matches(term, window) or not empty_prompt(cm._screen(term, 30, everything=True)):
        return
    report = receipt["report"]
    text = "%s %s (%s), %s:\n%s" % (marker, report.get("name") or report.get("from", "child"),
        report.get("from", "unknown session"), report.get("state", "done"), report.get("text", ""))
    receipt.update(status="submitted", submitted_at=time.time(), transcript=info["transcript"],
                   claude_pid=info["pid"], claude_session=info["sessionId"],
                   pane_id=term["pane_id"], window_pid=window["pid"])
    atomic_json(path, receipt)  # Record intent before typing; crash recovery checks the transcript.
    cm._type(term, text, True)
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if confirmed(info["transcript"], marker):
            receipt.update(status="delivered", delivered_at=time.time())
            atomic_json(path, receipt)
            return
        time.sleep(.2)


def pump(directory=None):
    directory = Path(directory or cm.DIR)
    with (directory / "report-delivery.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        discover(directory)
        parents = set()
        pending = [(path, load(path, {})) for path in (directory / "report-delivery").glob("*.json")]
        pending.sort(key=lambda item: item[1].get("queued_at", 0))
        for path, receipt in pending:
            status = receipt.get("status")
            if status not in {"queued", "submitted"}:
                continue
            if status == "queued":
                if receipt["parent"] in parents:
                    continue
                parents.add(receipt["parent"])
            try:
                deliver(path)
            except (OSError, ValueError, cm.subprocess.SubprocessError) as err:
                saved = load(path, receipt)
                saved["error"] = str(err)
                atomic_json(path, saved)
                print(f"report {receipt['report_id']}: {err}", flush=True)


if __name__ == "__main__":
    pump()
