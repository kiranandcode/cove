import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import cove_review as review
import cove_resources as resources
import cove_mcp

FIXTURE = Path(__file__).parent / "fixtures/termling-review"
CLEAN = {"repo": True, "dirty": False, "unpushed": 0, "head": "abc", "work_hash": "clean"}


class FakeCove:
    def __init__(self, directory):
        self.DIR = directory
        self.CMDS = str(Path(directory) / "commands.jsonl")
        self.STATUS = str(Path(directory) / "status")
        self.HERE = directory
        self.state = json.loads((FIXTURE / "state.json").read_text())
        self.lineage = json.loads((FIXTURE / "lineage.json").read_text())
        self.screens = json.loads((FIXTURE / "screens.json").read_text())
        self.killed = []
        self.closed = []
        self.scroll = "old history\n" * 10000
        self.reused = False
        self.fail_archive = False

    def send(self, path, command): return {"ok": True, "confirmed": True}
    def read_state(self): return self.state
    def read_lineage(self): return self.lineage
    def _terms(self, *args): return copy.deepcopy(self.state["terminals"])
    def _kitty_pid(self): return "700"
    def my_session(self): return "cove-999"
    def _events(self, sess): return []
    def _pids_of_session(self, sess): return (None, [])

    def _kitten(self, command, *args):
        if command == "ls":
            return json.dumps([{"tabs": [{"windows": [
                {"id": t["pane_id"], "pid": 100 + t["pane_id"],
                 "cmdline": ["abduco", "-a", "cove-666" if self.reused else t["session"]]}
                for t in self.state["terminals"] if t["session"] not in self.killed]}]}])
        pane = args[1].split(":")[1]
        if command == "get-text":
            if args[-1] == "all":
                if self.fail_archive: raise ValueError("scrollback unavailable")
                return self.scroll + self.screens[pane]
            return self.screens[pane]
        if command == "close-window":
            self.closed.append(pane)
            return ""
        raise AssertionError(command)

    def _kill_session(self, sess):
        # Verify complete archival exists before a kill, including > normal tail.
        metadata = list((Path(self.DIR) / "archive").glob("*/*/metadata.json"))
        assert metadata
        assert (metadata[-1].parent / "scrollback.txt").stat().st_size > 60000
        self.killed.append(sess)
        return True


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api = FakeCove(self.tmp.name)
        self.git = patch.object(review, "cwd_facts", return_value=CLEAN.copy()).start()
        self.addCleanup(patch.stopall)
        patch.object(review, "pty_usage", return_value={"used": 510, "limit": 999}).start()

    def approve(self, report, fact, scope="individual"):
        approval = {"review_id": report["review_id"], "fingerprint": fact["fingerprint"],
                    "decision": "close", "scope": scope, "ts": time.time()}
        path = Path(self.tmp.name) / "reviews" / f"{report['review_id']}.{fact['session']}.approval.json"
        review.atomic_json(path, approval)
        return path

    def close(self, ids):
        return review.close(self.api, ids, Path(self.tmp.name) / "archive")["results"]

    def test_fixture_inventory_and_dry_run(self):
        result = review.review(self.api, {"dry_run": True})
        self.assertEqual(result["counts"], {"close": 1, "keep": 2, "check": 3})
        self.assertEqual([f["ending"] for f in result["inventory"]],
                         ["finished", "unclear", "question", "shell", "usage_limit", "crash"])
        self.assertEqual(result["inventory"][1]["children"], ["cove-103"])
        self.assertFalse(list(Path(self.tmp.name).iterdir()))

    def test_uncertain_git_prevents_close(self):
        for git in ({"repo": None}, {"repo": True, "dirty": True, "unpushed": 0},
                    {"repo": True, "dirty": False, "unpushed": 2},
                    {"repo": True, "dirty": False, "unpushed": None}):
            with self.subTest(git=git):
                self.git.return_value = git
                self.assertEqual(review.inventory(self.api)["inventory"][0]["verdict"], "check")

    def test_busy_notification_children_and_missing_activity(self):
        for change, verdict in (({"busy": True}, "keep"), ({"attention": True}, "check"),
                                ({"last_activity": None}, "check"), ({"busy": None}, "check"),
                                ({"attention": None}, "check")):
            with self.subTest(change=change):
                api = FakeCove(self.tmp.name)
                api.state["terminals"][0].update(change)
                self.assertEqual(review.inventory(api)["inventory"][0]["verdict"], verdict)
        self.api.lineage["cove-103"]["parent"] = "cove-101"
        self.assertEqual(review.inventory(self.api)["inventory"][0]["verdict"], "keep")
        self.api.state["terminals"][0]["last_event"] = "Notification"
        self.assertEqual(review.inventory(self.api)["inventory"][0]["verdict"], "keep")

    def test_stop_is_not_completion(self):
        self.assertEqual(review.ending("Finished reading the file", "Stop"), "unclear")
        self.assertEqual(review.ending("Would you like a PR?", "done"), "question")

    def test_no_approval_no_side_effect(self):
        review.review(self.api, {})
        self.assertIn("missing approval", self.close(["cove-101"])[0]["error"])
        self.assertFalse(self.api.killed)
        self.assertFalse((Path(self.tmp.name) / "archive").exists())

    def test_archive_complete_and_no_cascade(self):
        result = review.review(self.api, {})
        self.approve(result, result["inventory"][1])
        # Busy remains unclosable even if individually selected.
        self.assertIn("busy", self.close(["cove-102"])[0]["error"])
        self.approve(result, result["inventory"][0])
        closed = self.close(["cove-101"])[0]
        self.assertTrue(closed["closed"])
        self.assertEqual(self.api.killed, ["cove-101"])
        saved = json.loads((Path(closed["archive"]) / "metadata.json").read_text())
        self.assertEqual(saved["termling"]["parent"], "cove-999")
        self.assertFalse(self.close(["cove-101"])[0]["closed"])

    def test_dirty_requires_individual_approval(self):
        self.git.return_value = dict(CLEAN, dirty=True)
        result = review.review(self.api, {})
        self.approve(result, result["inventory"][0], "group")
        self.assertIn("individual", self.close(["cove-101"])[0]["error"])
        self.assertFalse(self.api.killed)
        self.approve(result, result["inventory"][0])
        self.assertTrue(self.close(["cove-101"])[0]["closed"])

    def test_changes_invalidate_approval(self):
        for change in ("screen", "git", "busy", "identity", "children", "restart"):
            with self.subTest(change=change):
                self.api = FakeCove(self.tmp.name)
                self.git.return_value = CLEAN.copy()
                result = review.review(self.api, {})
                self.approve(result, result["inventory"][0])
                if change == "screen": self.api.screens["1"] += "new output"
                if change == "git": self.git.return_value = dict(CLEAN, work_hash="changed")
                if change == "busy": self.api.state["terminals"][0]["busy"] = True
                if change == "identity": self.api.reused = True
                if change == "children": self.api.lineage["cove-102"]["parent"] = "cove-101"
                if change == "restart": self.api._kitty_pid = lambda: "701"
                self.assertFalse(self.close(["cove-101"])[0]["closed"])
                self.assertFalse(self.api.killed)

    def test_archival_failure_never_kills(self):
        result = review.review(self.api, {})
        self.approve(result, result["inventory"][0])
        self.api.fail_archive = True
        self.assertIn("scrollback unavailable", self.close(["cove-101"])[0]["error"])
        self.assertFalse(self.api.killed)

    def test_expired_approval(self):
        result = review.review(self.api, {})
        path = self.approve(result, result["inventory"][0])
        approval = review.load(path)
        approval["ts"] -= 1801
        review.atomic_json(path, approval)
        self.assertIn("expired", self.close(["cove-101"])[0]["error"])

    def test_agent_can_refine_only_check_and_never_approve(self):
        result = review.review(self.api, {"dry_run": True})
        decision = {"id": "cove-103", "fingerprint": result["inventory"][2]["fingerprint"],
                    "verdict": "keep", "reason": "Screen asks for an API decision."}
        refined = review.review(self.api, {"decisions": [decision]})
        self.assertEqual(refined["inventory"][2]["verdict"], "keep")
        self.assertFalse(list(Path(self.tmp.name).rglob("*.approval.json")))
        decision["id"] = "cove-101"
        with self.assertRaisesRegex(ValueError, "only refine check"):
            review.review(self.api, {"decisions": [decision]})

    def test_sleeping_agent_remains_reviewable(self):
        self.api.screens["4"] = "💤 claude asleep since Wed 00:50 · type or scroll to wake"
        fact = review.inventory(self.api)["inventory"][3]
        self.assertEqual(fact["agent"], "claude")
        self.assertTrue(fact["asleep"])
        self.assertEqual(fact["verdict"], "check")

    def test_changed_work_during_archive_prevents_kill(self):
        result = review.review(self.api, {})
        self.approve(result, result["inventory"][0])
        real_archive = review.archive
        def changing_archive(*args):
            path = real_archive(*args)
            self.api.state["terminals"][0]["busy"] = True
            return path
        with patch.object(review, "archive", side_effect=changing_archive):
            self.assertIn("changed during archive", self.close(["cove-101"])[0]["error"])
        self.assertFalse(self.api.killed)

    def test_disk_failure_prevents_kill(self):
        result = review.review(self.api, {})
        self.approve(result, result["inventory"][0])
        with patch.object(review, "archive", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.close(["cove-101"])[0]["error"])
        self.assertFalse(self.api.killed)

    def test_replaced_review_cannot_apply(self):
        result = review.review(self.api, {})
        self.approve(result, result["inventory"][0])
        review.review(self.api, {})
        with self.assertRaisesRegex(ValueError, "another review replaced"):
            review.close(self.api, ["cove-101"], review_id=result["review_id"])
        self.assertFalse(self.api.killed)

    def test_native_output_timestamp_and_pane_identity(self):
        import struct
        hdr = [0] * 16
        hdr[0], hdr[6], hdr[15] = 0x4B4D454E, 1, int(time.time())
        (Path(self.tmp.name) / "term-1.rgba").write_bytes(struct.pack("<16I", *hdr))
        fact = review.inventory(self.api)["inventory"][0]
        self.assertEqual(fact["last_activity"], hdr[15])
        self.assertEqual(fact["verdict"], "check")
        hdr[6] = 1000
        (Path(self.tmp.name) / "term-1.rgba").write_bytes(struct.pack("<16I", *hdr))
        self.assertEqual(review.inventory(self.api)["inventory"][0]["last_activity"], 1000)

    def test_inherited_parent_environment_cannot_prove_identity(self):
        window = {"pid": 42, "cmdline": ["abduco", "-a", "cove-2"],
                  "env": {"COVE_SESSION": "cove-1", "COVE_SPAWN_SESSION": "cove-2"}}
        self.assertFalse(review.identity_matches({"session": "cove-1"}, window))
        self.assertTrue(review.identity_matches({"session": "cove-2"}, window))
        window["cmdline"] = ["cat", "cove-1"]
        self.assertFalse(review.identity_matches({"session": "cove-1"}, window))
        window["cmdline"] = ["/bin/sh", "/tmp/cove-shell.sh"]
        self.assertTrue(review.identity_matches({"session": "cove-2"}, window))

    def test_numeric_or_traversal_ids_rejected(self):
        for ids in ([1], ["1"], ["../x"], ["cove-1/../2"], []):
            with self.assertRaises(ValueError): self.close(ids)

    def test_resources_full_board_and_ptys(self):
        self.assertEqual(resources.spawn_error({"used": 10, "limit": 511}, {"used": 256, "limit": 256}),
                         "board full: 256 of 256 slots; close termlings (review_termlings)")
        self.assertIn("out of ptys: 510 of 511", resources.spawn_error({"used": 510, "limit": 511}, {"used": 1, "limit": 1024}))
        self.assertIn("out of ptys", resources.spawn_error({}, {"used": 1, "limit": None}, "[Errno 6] Device not configured"))
        self.assertIsNone(resources.spawn_error({"used": 500, "limit": 999}, {"used": 258, "limit": 1024}))

    def test_capacity_file_must_match_running_kitty(self):
        review.atomic_json(Path(self.tmp.name) / "capacity.json", {"pid": 700, "used": 258, "limit": 1024})
        self.assertEqual(resources.slot_usage(self.tmp.name, "700", [])["limit"], 1024)
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(resources.slot_usage(self.tmp.name, "701", [])["limit"])

    def test_pty_warning_threshold(self):
        with patch.object(resources.sys, "platform", "darwin"), patch.object(resources.os, "listdir", return_value=[f"ttys{i:03d}" for i in range(85)] + ["tty", "ttysbad"]), patch.object(resources.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "100\n", "")):
            self.assertTrue(resources.pty_usage()["warning"])
            self.assertEqual(resources.pty_usage()["used"], 85)

    def test_spawn_preflight_fails_before_board_mutation(self):
        with patch.object(cove_mcp.cove_resources, "pty_usage", return_value={"used": 10, "limit": 999}), patch.object(cove_mcp.cove_resources, "slot_usage", return_value={"used": 256, "limit": 256}), patch.object(cove_mcp, "_terms", return_value=[]), patch.object(cove_mcp, "send") as send:
            with self.assertRaisesRegex(ValueError, "board full: 256 of 256"):
                cove_mcp._call_tool("spawn", {"name": "test"})
            send.assert_not_called()


class GitTest(unittest.TestCase):
    def test_actual_repository_dirty_untracked_and_unpushed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True, text=True).stdout.strip()
            git("init")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Test")
            (root / "tracked").write_text("before")
            git("add", ".")
            git("commit", "-m", "initial")
            self.assertIsNone(review.git_facts(tmp)["unpushed"])
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            self.assertEqual(review.git_facts(tmp)["unpushed"], 0)
            (root / "tracked").write_text("after")
            self.assertTrue(review.git_facts(tmp)["dirty"])
            git("commit", "-am", "local change")
            self.assertEqual(review.git_facts(tmp)["unpushed"], 1)
            (root / "sub").mkdir()
            (root / "sub/untracked").write_text("one")
            first = review.git_facts(str(root / "sub"))
            self.assertTrue(first["dirty"])
            (root / "sub/untracked").write_text("longer")
            self.assertNotEqual(first["work_hash"], review.git_facts(tmp)["work_hash"])
            git("checkout", "--detach")
            self.assertEqual(review.git_facts(tmp)["unpushed"], 1)

    def test_missing_directory_is_unknown(self):
        self.assertIsNone(review.git_facts("/nonexistent/cove-test")["repo"])


if __name__ == "__main__":
    unittest.main()
