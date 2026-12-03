import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import cove_mcp as cm
import cove_reports as reports
from cove_review import atomic_json, load


class ReportsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "mail").mkdir()
        self.messages = []
        for name, value in (("DIR", str(self.root)), ("MAIL", str(self.root / "mail")),
                            ("CMDS", str(self.root / "commands.jsonl"))):
            patch.object(cm, name, value).start()
        patch.object(cm, "_mail", side_effect=lambda parent: list(self.messages)).start()
        self.addCleanup(patch.stopall)
        (self.root / "mail/cove-1.jsonl").touch()
        self.term = {"session": "cove-1", "pane_id": 1}
        self.window = {"pid": 44, "cmdline": ["abduco", "-a", "cove-1"]}
        self.transcript = self.root / "claude.jsonl"
        self.transcript.write_text("")
        self.info = {"pid": 55, "sessionId": "abc", "status": "idle", "transcript": str(self.transcript)}
        patch.object(cm, "_terms", return_value=[self.term]).start()
        patch.object(reports, "windows", return_value={1: self.window}).start()
        self.session = patch.object(reports, "claude_session", return_value=self.info).start()
        self.screen = patch.object(cm, "_screen", return_value="─────────\n❯\n──────────\n? for shortcuts").start()
        self.typed = patch.object(cm, "_type", side_effect=self.receive).start()

    def receive(self, term, text, enter):
        self.transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")

    def add(self, key="a" * 32):
        self.messages.append({"report_id": key, "from": "cove-2", "text": "Finished the change.", "state": "done"})
        reports.discover(self.root)
        return self.root / "report-delivery" / (key + ".json")

    def test_delivers_report_without_waiting_for_siblings_or_hooks(self):
        path = self.add()
        reports.deliver(path)
        self.typed.assert_called_once()
        self.screen.assert_called_once_with(self.term, 30, everything=True)
        self.assertEqual(load(path)["status"], "delivered")
        reports.deliver(path)
        self.typed.assert_called_once()

    def test_busy_or_nonempty_prompt_defers(self):
        path = self.add()
        self.session.return_value = dict(self.info, status="working")
        reports.deliver(path)
        self.typed.assert_not_called()
        self.session.return_value = self.info
        self.screen.return_value = "────\n❯\nold response\n────\n❯ unfinished user draft"
        reports.deliver(path)
        self.typed.assert_not_called()
        self.assertEqual(load(path)["status"], "queued")

    def test_identity_mismatch_never_types(self):
        path = self.add()
        self.window["cmdline"][-1] = "cove-999"
        reports.deliver(path)
        self.typed.assert_not_called()

    def test_crash_after_send_does_not_duplicate(self):
        path = self.add()
        receipt = load(path)
        receipt.update(status="submitted", transcript=str(self.transcript))
        atomic_json(path, receipt)
        self.receive({}, "[cove report " + "a" * 32 + "] received", True)
        reports.deliver(path)
        self.typed.assert_not_called()
        self.assertEqual(load(path)["status"], "delivered")

    def test_tool_result_is_not_delivery_confirmation(self):
        marker = "[cove report " + "a" * 32 + "]"
        self.transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": marker}]}}))
        self.assertFalse(reports.confirmed(self.transcript, marker))

    def test_long_paste_transcript_wrapper_confirms_delivery(self):
        marker = "[cove report " + "a" * 32 + "]"
        text = '\n\n<pasted_content id="caee">\n' + marker + ' long report\n</pasted_content id="caee">'
        self.transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": text}}))
        self.assertTrue(reports.confirmed(self.transcript, marker))

    def test_old_server_new_reports_are_discovered_without_replaying_history(self):
        self.messages.append({"from": "cove-2", "text": "historical"})
        reports.discover(self.root)
        self.assertEqual(len(list((self.root / "report-delivery").glob("*.json"))), 1)
        self.messages.append({"from": "cove-2", "text": "fresh old-server report"})
        reports.discover(self.root)
        paths = list((self.root / "report-delivery").glob("*.json"))
        self.assertEqual(len(paths), 2)
        self.assertEqual(sum(load(p).get("status") == "queued" for p in paths), 1)

    def test_report_tool_returns_queued_not_delivered(self):
        with patch.object(cm, "my_session", return_value="cove-2"), patch.object(cm, "read_lineage", return_value={"cove-2": {"parent": "cove-1"}}), patch.object(cm, "me", return_value={}):
            result = cm._call_tool("report", {"text": "hello"})
        self.assertEqual(result["delivery"], "queued")
        self.assertEqual(len(result["report_id"]), 32)
        self.assertIn("report_ready", (self.root / "commands.jsonl").read_text())
        self.assertIn("report", cm.RELAYED)

    def test_wait_reads_preexisting_reports_and_only_consumes_snapshot(self):
        self.messages.append({"from": "cove-2", "text": "already arrived"})
        lineage = {"cove-2": {"parent": "cove-1", "seen": 0}}
        consumed = []
        with patch.object(cm, "my_session", return_value="cove-1"), patch.object(cm, "read_lineage", return_value=lineage), patch.object(cm, "_terms", return_value=[{"session": "cove-2", "id": 2}]), patch.object(cm, "_events", return_value=[]), patch.object(cm, "_mark_sent", side_effect=lambda s, report_count=None: consumed.append((s, report_count))):
            result = cm._call_tool("wait", {"timeout": 0})
        self.assertEqual(result["finished"]["cove-2"]["reports"][0]["text"], "already arrived")
        self.assertEqual(consumed, [("cove-2", 1)])


if __name__ == "__main__":
    unittest.main()
