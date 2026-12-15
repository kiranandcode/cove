"""request_action / approval card: agents acting on termlings they didn't spawn.

python3 -m unittest discover -s cove/tests -p test_approval.py
(runs the headless Godot card test too when `godot` is on PATH)
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import cove_mcp
import cove_approve as ap

COVE = Path(__file__).resolve().parents[1]

TERMS = [
    {"id": 1, "pane_id": 11, "session": "cove-1", "name": "lead", "agent": "claude", "cwd": "/w/lead"},
    {"id": 2, "pane_id": 12, "session": "cove-2", "name": "kid", "agent": "shell", "cwd": "/w/kid"},
    {"id": 3, "pane_id": 13, "session": "cove-3", "name": "build", "agent": "shell", "cwd": "/w/a"},
    {"id": 4, "pane_id": 14, "session": "cove-4", "name": "tests", "agent": "shell", "cwd": "/w/b"},
    {"id": 5, "pane_id": 15, "session": "cove-5", "name": "other-agent", "agent": "claude", "cwd": "/w/c"},
]
LINEAGE = {"cove-2": {"parent": "cove-1"}, "cove-3": {"parent": "cove-5"}, "cove-4": {"parent": "cove-5"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cove-approval-test-")
        d = self.tmp
        Path(d, "state.json").write_text(json.dumps({"terminals": TERMS, "zones": [
            {"id": "z1", "name": "pen", "rect": [0, 0, 100, 100]}]}))
        Path(d, "lineage.json").write_text(json.dumps(LINEAGE))
        self.typed, self.keys, self.cmds, self.killed = [], [], [], []
        self.reply_error = None
        env = {"COVE_SESSION": "cove-1", "COVE_REMOTE": ""}
        self.patches = [
            patch.dict(os.environ, env),
            patch.object(cove_mcp, "DIR", d), patch.object(cove_mcp, "STATE", d + "/state.json"),
            patch.object(cove_mcp, "BOARD", d + "/board.json"), patch.object(cove_mcp, "CMDS", d + "/commands.jsonl"),
            patch.object(cove_mcp, "LINEAGE", d + "/lineage.json"),
            patch.object(ap, "LOG", d + "/approvals.jsonl"),
            patch.object(cove_mcp, "_type", lambda t, text, enter: self.typed.append((t["session"], text, enter))),
            patch.object(cove_mcp, "_kitten", self._kitten),
            patch.object(cove_mcp, "_reattached", lambda t: t),
            patch.object(cove_mcp, "_kill_session", lambda s: self.killed.append(s) or True),
            patch.object(cove_mcp, "_kitty_pid", lambda: ""),
            patch.object(cove_mcp, "_notify", lambda *a, **k: None),
            patch.object(cove_mcp, "send", self._send),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _kitten(self, cmd, *args, **kw):
        if cmd == "send-key":
            self.keys.append((args[1], args[2]))
        return ""

    def _send(self, path, obj):
        self.cmds.append(obj)
        if self.reply_error and obj.get("cmd") == "approval_open":
            raise ValueError(self.reply_error)
        return {"ok": True, "confirmed": True}

    def call(self, name, **args):
        return cove_mcp.call_tool(name, args)

    def ask(self, **kw):
        args = dict(targets=["build", "tests"], action="send", text="fg", reason="resume stopped jobs", wait=0)
        args.update(kw)
        return self.call("request_action", **args)

    def decide(self, rid, decision="approve", sessions=None, grant=0, ts=None):
        req = json.loads(Path(self.tmp, "approvals", rid + ".request.json").read_text())
        sessions = [t["session"] for t in req["needs"]] if sessions is None else sessions
        Path(self.tmp, "approvals", rid + ".decision.json").write_text(json.dumps({
            "id": rid, "decision": decision, "sessions": sessions if decision == "approve" else [],
            "grant_minutes": grant, "ts": ts or time.time(), "by": "kiran (the user, in the Cove)",
            "via": "Cove approval card"}))

    def log(self):
        p = Path(self.tmp, "approvals.jsonl")
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


class TestApproval(Base):
    def test_default_deny_points_to_request_action(self):
        with self.assertRaisesRegex(ValueError, "request_action"):
            self.call("send", to="build", text="fg")
        self.call("send", to="kid", text="ls")   # own child: unchanged
        self.assertEqual(self.typed, [("cove-2", "ls", True)])

    def test_reason_required(self):
        with self.assertRaisesRegex(ValueError, "reason"):
            self.ask(reason=" ")

    def test_only_children_runs_without_asking(self):
        r = self.ask(targets=["kid"])
        self.assertEqual(r["status"], "allowed")
        self.assertEqual(self.typed, [("cove-2", "fg", True)])
        self.assertFalse(Path(self.tmp, "approvals").exists())

    def test_pending_then_partial_approval_with_grant(self):
        r = self.ask(targets=["build", "tests", "kid"])
        self.assertEqual(r["status"], "pending")
        rid = r["request_id"]
        req = json.loads(Path(self.tmp, "approvals", rid + ".request.json").read_text())
        self.assertEqual([t["session"] for t in req["needs"]], ["cove-3", "cove-4"])
        self.assertEqual([t["session"] for t in req["allowed"]], ["cove-2"])
        self.assertEqual(req["summary"], 'type "fg" then Enter')
        self.assertIn({"cmd": "approval_open", "id": rid}, self.cmds)
        self.assertEqual(self.typed, [])                         # nothing before the user decides
        self.assertIsNone(ap.execute(cove_mcp, rid))
        self.decide(rid, sessions=["cove-3"], grant=10)          # tests unticked
        res = ap.execute(cove_mcp, rid)
        self.assertEqual(res["status"], "approved")
        self.assertEqual(res["approved"], ["cove-3"])
        self.assertEqual(res["denied"], ["cove-4"])
        self.assertEqual(sorted(s for s, _, _ in self.typed), ["cove-2", "cove-3"])
        self.assertEqual(res["grant"]["minutes"], 10)
        self.assertEqual(self.call("request_status", request_id=rid, wait=0)["status"], "approved")
        # Executes once, even if asked again.
        ap.execute(cove_mcp, rid)
        self.assertEqual(len(self.typed), 2)
        # The grant: plain send now works on build (logged), not on tests, and not place.
        self.call("send", to="build", text="jobs")
        self.assertEqual(self.typed[-1], ("cove-3", "jobs", True))
        with self.assertRaisesRegex(ValueError, "request_action"):
            self.call("send", to="tests", text="jobs")
        with self.assertRaisesRegex(ValueError, "request_action"):
            self.call("place", id="build", frame="pen")
        ev = [e["event"] for e in self.log()]
        self.assertEqual(ev, ["requested", "decided", "executed", "acted"])
        dec = self.log()[1]
        self.assertEqual(dec["by"], "kiran (the user, in the Cove)")
        self.assertEqual(dec["unticked"], ["cove-4"])
        self.assertEqual(dec["requester"]["session"], "cove-1")
        self.assertTrue(self.log()[3]["allowed_by"].startswith("grant:"))

    def test_grant_is_per_agent_and_expires(self):
        rid = self.ask()["request_id"]
        self.decide(rid, grant=10, ts=time.time() - 11 * 60)
        # decided 11 minutes ago is still within the request's window, but the grant is over
        req_p = Path(self.tmp, "approvals", rid + ".request.json")
        req = json.loads(req_p.read_text()); req["ts"] -= 12 * 60; req_p.write_text(json.dumps(req))
        ap.execute(cove_mcp, rid)
        with self.assertRaisesRegex(ValueError, "request_action"):
            self.call("send", to="build", text="x")
        rid = self.ask()["request_id"]
        self.decide(rid, grant=10)
        ap.execute(cove_mcp, rid)
        with patch.dict(os.environ, {"COVE_SESSION": "cove-5"}):
            # another agent gets nothing from cove-1's grant (cove-5 owns build, so use a non-child)
            with self.assertRaisesRegex(ValueError, "request_action"):
                self.call("send", to="lead", text="x")
        self.call("send", to="build", text="ok")

    def test_deny_runs_nothing(self):
        rid = self.ask(targets=["build", "kid"])["request_id"]
        self.decide(rid, decision="deny")
        res = ap.execute(cove_mcp, rid)
        self.assertEqual(res["status"], "denied")
        self.assertEqual(res["denied"], ["cove-3"])
        self.assertEqual(self.typed, [])   # not even the child: the batch was refused

    def test_forged_decision_is_rejected(self):
        rid = self.ask(targets=["build"])["request_id"]
        self.decide(rid, sessions=["cove-3", "cove-5"])   # cove-5 was never asked about
        res = ap.execute(cove_mcp, rid)
        self.assertEqual(res["status"], "denied")
        self.assertEqual(self.typed, [])
        rid = self.ask(targets=["build"])["request_id"]
        self.decide(rid, ts=time.time() + 3600)           # after the request expired
        self.assertEqual(ap.execute(cove_mcp, rid)["status"], "denied")

    def test_expiry(self):
        rid = self.ask()["request_id"]
        p = Path(self.tmp, "approvals", rid + ".request.json")
        req = json.loads(p.read_text()); req["expires"] = time.time() - 1; p.write_text(json.dumps(req))
        res = self.call("request_status", request_id=rid, wait=5)
        self.assertEqual(res["status"], "expired")
        self.assertEqual(self.typed, [])

    def test_blocking_call_returns_after_decision(self):
        import threading
        def later():
            for _ in range(100):
                time.sleep(0.1)
                d = Path(self.tmp, "approvals")
                names = sorted(n for n in os.listdir(d) if n.endswith(".request.json")) if d.exists() else []
                if names:
                    return self.decide(names[0].split(".")[0])
        threading.Thread(target=later).start()
        with patch.object(ap, "_await", wraps=ap._await):
            t0 = time.time()
            r = self.ask(wait=30)
        self.assertEqual(r["status"], "approved")   # the caller takes over the executor after ~3s
        self.assertLess(time.time() - t0, 10)

    def test_keys_kill_place(self):
        rid = self.ask(targets=["build"], text=None, keys=["ctrl+c"])["request_id"]
        self.decide(rid); ap.execute(cove_mcp, rid)
        self.assertEqual(self.keys, [("id:13", "ctrl+c")])
        rid = self.ask(targets=["build"], action="place", frame="pen")["request_id"]
        self.decide(rid); ap.execute(cove_mcp, rid)
        self.assertIn({"cmd": "place", "id": 3, "teleport": False, "zone": "z1"}, self.cmds)
        rid = self.ask(targets=["build"], action="kill")["request_id"]
        self.decide(rid, grant=30)        # a kill can't carry a grant: rejected outright
        self.assertEqual(ap.execute(cove_mcp, rid)["status"], "denied")
        rid = self.ask(targets=["tests"], action="kill")["request_id"]
        self.decide(rid); res = ap.execute(cove_mcp, rid)
        self.assertEqual(self.killed, ["cove-4"])   # never cascades
        self.assertTrue(json.loads(Path(self.tmp, "lineage.json").read_text())["cove-4"]["dead"])
        with self.assertRaisesRegex(ValueError, "request_action"):
            self.call("kill", id="build")

    def test_status_is_private_and_open_requests_capped(self):
        rid = self.ask()["request_id"]
        with patch.dict(os.environ, {"COVE_SESSION": "cove-5"}):
            with self.assertRaisesRegex(ValueError, "isn't yours"):
                self.call("request_status", request_id=rid, wait=0)
        self.ask(); self.ask()
        with self.assertRaisesRegex(ValueError, "already have 3"):
            self.ask()
        with self.assertRaisesRegex(ValueError, "bad approval request id"):
            ap.execute(cove_mcp, "../../etc/passwd")

    def test_old_cove_cancels(self):
        self.reply_error = "unknown command: approval_open"
        with self.assertRaisesRegex(ValueError, "no approval card"):
            self.ask()
        self.assertEqual([e["event"] for e in self.log()], ["requested", "decided"])
        self.assertEqual(self.log()[1]["by"], "cancelled")

    def test_no_tool_can_decide(self):
        names = {t["name"] for t in cove_mcp.TOOLS}
        self.assertIn("request_action", names)
        props = set()
        for t in cove_mcp.TOOLS:
            props |= set(t["inputSchema"].get("properties", {}))
        self.assertFalse(props & {"decision", "approve", "approved", "grant_minutes"})
        self.assertIn("request_action", cove_mcp.RELAYED)


@unittest.skipUnless(shutil.which("godot"), "godot not on PATH")
class TestCard(Base):
    def test_card_writes_a_decision_the_executor_accepts(self):
        rid = self.ask(targets=["build", "tests", "kid"])["request_id"]
        log = Path(self.tmp, "godot.log")
        r = subprocess.run(["godot", "--headless", "--log-file", str(log), "--path", str(COVE),
                            "--script", "res://tests/test_approval.gd", "--", self.tmp],
                           capture_output=True, text=True, timeout=120)
        out = r.stdout + r.stderr
        self.assertIn("APPROVAL CARD OK", out, out[-3000:])
        dec = json.loads(Path(self.tmp, "approvals", rid + ".decision.json").read_text())
        self.assertEqual(dec["sessions"], ["cove-3"])   # the test unticked "tests"
        res = ap.execute(cove_mcp, rid)
        self.assertEqual(res["status"], "approved", res)
        self.assertEqual(res["grant"]["minutes"], 30)
        self.assertEqual(sorted(s for s, _, _ in self.typed), ["cove-2", "cove-3"])


if __name__ == "__main__":
    unittest.main()
