"""cove_profiles medic: which Claude agents to move off an account that ran out,
and the tolerant session-file read the switch depends on.

    python3 -m unittest tests/test_medic.py
"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import cove_profiles as cp  # noqa: E402


class Medic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (cp.LIMITS, cp.names, cp.config_dir, cp.logged_in, cp.selected, cp.STATE,
                      cp.screen_lines, cp.remote_link, cp.remote_call, cp.profile_email, cp.usage_rows)
        self.usage = []
        cp.usage_rows = lambda: self.usage
        cp.screen_lines = lambda pane: self.screens.get(pane, [])
        cp.remote_link = lambda sess: self.links.get(sess, {})
        cp.remote_call = lambda host, *a, **k: self.remote(host, *a)
        cp.profile_email = lambda n: n + "@x"
        self.screens, self.links = {}, {}
        cp.LIMITS = os.path.join(self.tmp, "limits.jsonl")
        cp.STATE = self.tmp
        cp.names = lambda: ["default", "basis", "leannyc"]
        cp.config_dir = lambda n: os.path.join(self.tmp, n)
        cp.logged_in = lambda n: True
        cp.selected = lambda: "default"
        for n in cp.names():
            os.makedirs(os.path.join(self.tmp, n, "sessions"))

    def tearDown(self):
        (cp.LIMITS, cp.names, cp.config_dir, cp.logged_in, cp.selected, cp.STATE,
         cp.screen_lines, cp.remote_link, cp.remote_call, cp.profile_email, cp.usage_rows) = self.saved

    def test_pick_skips_a_nearly_used_account_for_the_least_used(self):
        # leannyc ran out; default is at 99% this week, basis at 11%: go to basis.
        cp.record_limit("leannyc", "You've hit your limit · resets 9pm")
        self.usage = [dict(name="default", logged_in=True, out=False, pct=99, resets=0),
                      dict(name="basis", logged_in=True, out=False, pct=11, resets=0),
                      dict(name="leannyc", logged_in=True, out=True, pct=100, resets=0)]
        self.assertEqual(cp.pick("leannyc")[0], "basis")

    def test_pick_never_picks_an_account_the_dashboard_says_is_out(self):
        cp.record_limit("leannyc", "You've hit your limit · resets 9pm")
        self.usage = [dict(name="default", logged_in=True, out=True, pct=100, resets=0),
                      dict(name="basis", logged_in=True, out=False, pct=40, resets=0)]
        self.assertEqual(cp.pick("leannyc")[0], "basis")

    def remote(self, host, cmd, pid, *rest):
        return {"email": "leannyc@x", "sid": "r1", "ccd": "/h/.autopilot/claude/leannyc@x",
                "argv": ["claude"], "cwd": "/h"}

    def session(self, profile, pid, sid, status, updated, trailing=""):
        with open(os.path.join(self.tmp, profile, "sessions", "%d.json" % pid), "w") as f:
            f.write(json.dumps({"pid": pid, "sessionId": sid, "status": status,
                                "statusUpdatedAt": int(updated * 1000)}) + trailing)

    def limit(self, profile, sid, at):
        with open(cp.LIMITS, "a") as f:
            f.write(json.dumps({"profile": profile, "session": sid, "source": "hook", "at": at,
                                "text": "You've hit your weekly limit · resets Dec 31 at 3am"}) + "\n")

    def test_stuck_agent_moves_to_an_account_with_usage(self):
        now = time.time()
        self.session("leannyc", 10, "s1", "busy", now - 60)
        self.limit("leannyc", "s1", now - 30)
        plan = cp.medic_plan([("cove-1", 10, 5)])
        self.assertEqual([(p["session"], p["from"], p["to"]) for p in plan], [("cove-1", "leannyc", "default")])

    def test_agent_that_carried_on_after_the_limit_stays(self):
        now = time.time()
        self.session("leannyc", 10, "s1", "idle", now - 10)
        self.limit("leannyc", "s1", now - 30)
        self.assertEqual(cp.medic_plan([("cove-1", 10, 5)]), [])

    def test_no_limit_record_means_no_move(self):
        self.session("leannyc", 10, "s1", "busy", time.time())
        self.assertEqual(cp.medic_plan([("cove-1", 10, 5)]), [])

    def test_misfiled_limit_is_noted_for_the_account_it_runs_on(self):
        now = time.time()
        self.session("basis", 11, "s2", "busy", now - 60)
        self.limit("default", "s2", now - 30)   # the hook said default
        plan = cp.medic_plan([("cove-2", 11, 6)])
        self.assertEqual(plan[0]["from"], "basis")
        self.assertNotIn(plan[0]["to"], ("basis", "default"))
        self.assertIn("basis", cp.limits())

    def test_misfiled_limit_that_has_reset_is_not_renewed(self):
        # Hit two hours ago, reset an hour ago: the medic must not mark the
        # account out again (parsed from now, "resets" would roll to tomorrow).
        import datetime
        now = time.time()
        reset = datetime.datetime.fromtimestamp(now - 3600)
        text = "You've hit your weekly limit · resets %s at %s" % (
            reset.strftime("%b %-d"), reset.strftime("%-I%p").lower())
        self.session("basis", 11, "s2", "busy", now - 7300)
        with open(cp.LIMITS, "a") as f:
            f.write(json.dumps({"profile": "default", "session": "s2", "source": "hook",
                                "at": now - 7200, "text": text}) + "\n")
        self.assertEqual(cp.medic_plan([("cove-2", 11, 6)]), [])
        self.assertNotIn("basis", cp.limits())

    def test_every_account_out_means_nowhere_to_go(self):
        now = time.time()
        self.session("leannyc", 10, "s1", "busy", now - 60)
        for n in cp.names():
            self.limit(n, "s1", now - 30)
        self.assertEqual(cp.medic_plan([("cove-1", 10, 5)]), [])

    def test_session_file_with_trailing_brace_still_reads(self):
        # Claude rewrites sessions/PID.json without truncating.
        self.session("leannyc", 12, "s3", "idle", time.time(), trailing="}")
        self.assertEqual(cp.claude_session_info(12).get("status"), "idle")


FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "medic")


def screen(name):
    """A real termling screen, saved from the Cove (kitten @ get-text)."""
    with open(os.path.join(FIX, name)) as f:
        return f.read().rstrip().splitlines()[-60:]


class Screens(unittest.TestCase):
    def test_stuck_screens_show_their_limit_line(self):
        self.assertIn("resets Dec 19", cp.screen_limit(screen("stuck-local.txt")))
        self.assertIn("resets Dec 16", cp.screen_limit(screen("stuck-remote.txt")))

    def test_typed_after_the_limit_is_not_stuck(self):
        # an old limit with "status" typed in the box since: the user has it
        self.assertEqual(cp.screen_limit(screen("typed-after-limit.txt")), "")

    def test_spinner_counts_as_working(self):
        self.assertTrue(cp.busy_screen(["✢ Infusing… (24s · ↓ 1.6k tokens · thinking)"]))
        self.assertTrue(cp.busy_screen(["✳ Boondoggling… (2m 3s · thinking)"]))
        self.assertFalse(cp.busy_screen(["✻ Churned for 23s · done Monday 10:18 PM"]))

    def test_working_screen_is_not_stuck(self):
        self.assertEqual(cp.screen_limit(screen("working.txt")), "")

    def test_remote_resume_keeps_flags_and_drops_the_first_prompt(self):
        argv = ["claude", "--model", "claude-sonnet-5", "--permission-mode", "auto",
                "--disallowedTools", "Agent", "Task", "--", "Read WORKER.md and work"]
        self.assertEqual(cp.resume_argv_remote(argv, "S"),
                         ["claude", "--model", "claude-sonnet-5", "--permission-mode", "auto",
                          "--disallowedTools", "Agent", "Task", "--resume", "S"])
        self.assertEqual(cp.resume_argv_remote(["claude", "--resume", "OLD", "--permission-mode", "auto"], "S"),
                         ["claude", "--permission-mode", "auto", "--resume", "S"])


class Dialog(unittest.TestCase):
    def test_limit_dialog_is_read_as_a_limit_with_its_reset(self):
        self.assertEqual(cp.screen_dialog(screen("limit-dialog.txt")), "You've hit your limit · resets 9pm")
        self.assertIsNotNone(cp.parse_reset(cp.screen_dialog(screen("limit-dialog.txt"))))

    def test_other_screens_are_not_the_dialog(self):
        for f in ("stuck-local.txt", "working.txt", "typed-after-limit.txt"):
            self.assertEqual(cp.screen_dialog(screen(f)), "", f)


class MedicScreens(Medic):
    def setUp(self):
        super().setUp()
        self.saved_moves = cp.MOVES
        cp.MOVES = os.path.join(self.tmp, "moves.json")

    def tearDown(self):
        cp.MOVES = self.saved_moves
        super().tearDown()

    def test_just_moved_agent_showing_its_old_limit_line_stays(self):
        # A resumed Claude redraws its history, ending on the old account's limit.
        self.session("basis", 10, "s1", "idle", time.time())
        self.screens[5] = screen("stuck-local.txt")
        cp.note_move("cove-1")
        self.assertEqual(cp.medic_plan([("cove-1", 10, 5)]), [])
        self.assertNotIn("basis", cp.limits())

    def test_long_moved_agent_showing_its_old_limit_line_stays(self):
        # 2026-12-15: the medic moved a session default -> basis; 12 min later
        # (past MOVE_QUIET_S) the idle screen still ended on default's limit
        # line and the medic filed it under basis, marking basis out for days.
        now = time.time()
        self.session("basis", 10, "s1", "idle", now - 700)
        self.screens[5] = screen("stuck-local.txt")
        lim = cp.screen_limit(self.screens[5])
        with open(cp.LIMITS, "a") as f:
            f.write(json.dumps({"profile": "default", "session": "s1", "source": "hook",
                                "at": now - 720, "text": lim}) + "\n")
        os.makedirs(os.path.dirname(cp.MOVES), exist_ok=True)
        with open(cp.MOVES, "w") as f:
            json.dump({"cove-1": now - 700}, f)
        self.assertEqual(cp.medic_plan([("cove-1", 10, 5)]), [])
        self.assertNotIn("basis", cp.limits())

    def test_just_moved_agent_at_the_limit_dialog_moves_on(self):
        cp.names = lambda: ["default", "basis", "leannyc", "kirang01"]
        os.makedirs(os.path.join(self.tmp, "kirang01", "sessions"), exist_ok=True)
        self.session("kirang01", 10, "s1", "idle", time.time())
        self.screens[5] = screen("limit-dialog.txt")
        cp.note_move("cove-1")
        plan = cp.medic_plan([("cove-1", 10, 5)])
        self.assertEqual(plan[0]["from"], "kirang01")
        self.assertIn("kirang01", cp.limits())

    def test_local_agent_stuck_on_screen_moves_without_a_hook_record(self):
        self.session("leannyc", 10, "s1", "busy", time.time() - 600)
        self.screens[5] = screen("stuck-local.txt")
        plan = cp.medic_plan([("cove-1", 10, 5)])
        self.assertEqual([(p["from"], p["to"]) for p in plan], [("leannyc", "default")])

    def test_remote_agent_stuck_on_screen_moves_with_its_host(self):
        self.screens[7] = screen("stuck-remote.txt")
        self.links["cove-9"] = {"host": "aws-dev", "pid": 4242, "connected": True}
        cp_email = cp.email_profile
        cp.email_profile = lambda e: e.split("@")[0]
        try:
            plan = cp.medic_plan([("cove-9", 99, 7)])
        finally:
            cp.email_profile = cp_email
        self.assertEqual(len(plan), 1)
        self.assertEqual((plan[0]["host"], plan[0]["rpid"], plan[0]["from"], plan[0]["to_email"]),
                         ("aws-dev", 4242, "leannyc", "default@x"))

    def test_remote_agent_working_stays(self):
        self.screens[7] = screen("working.txt")
        self.links["cove-9"] = {"host": "aws-dev", "pid": 4242, "connected": True}
        self.assertEqual(cp.medic_plan([("cove-9", 99, 7)]), [])


if __name__ == "__main__":
    unittest.main()
