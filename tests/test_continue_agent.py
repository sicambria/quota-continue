#!/usr/bin/env python3
"""Tests: unit parsers + integration through real ptys (stdlib only)."""
import datetime
import importlib.machinery
import importlib.util
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
loader = importlib.machinery.SourceFileLoader(
    "continue_agent", os.path.join(ROOT, "continue-agent"))
spec = importlib.util.spec_from_loader("continue_agent", loader)
ca = importlib.util.module_from_spec(spec)
loader.exec_module(ca)

# L3: wrappers now always publish instances/ under default_state_dir();
# point XDG at a scratch dir so tests never touch the real state dir.
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp(prefix="qc-xdg-")


def make_rollout(d, cwd, resets_at, used=100.0, sec_used=None,
                 thread_source="user", task_error="unset"):
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "rollout-2026-12-29T00-00-00-deadbeef.jsonl")
    secondary = None
    if sec_used is not None:
        secondary = {"used_percent": sec_used, "window_minutes": 10080,
                     "resets_at": resets_at + 500000}
    lines = [
        {"type": "session_meta", "payload": {
            "cwd": cwd, "id": "x", "thread_source": thread_source}},
        {"type": "event_msg", "payload": {"rate_limits": {
            "primary": {"used_percent": used, "window_minutes": 300,
                        "resets_at": resets_at},
            "secondary": secondary}}},
        # newest line: null "premium" entry must not hide the capped line
        {"type": "event_msg", "payload": {"rate_limits": {
            "primary": None, "secondary": None}}},
    ]
    if task_error != "unset":
        err = {"codex_error_info": task_error} if task_error else None
        lines.append({"type": "event_msg", "payload": {
            "type": "task_complete", "error": err}})
    with open(path, "w") as f:
        for ln in lines:
            f.write(json.dumps(ln) + "\n")
    return path


class ParseTests(unittest.TestCase):
    def test_try_again_12h(self):
        now = datetime.datetime(2026, 12, 29, 21, 0)
        self.assertEqual(
            ca.parse_try_again("x try again at 11:14 PM.", now), (23, 14))
        self.assertEqual(
            ca.parse_try_again("try again at 12:09 AM", now), (0, 9))
        self.assertEqual(
            ca.parse_try_again("try again at 12:09 PM", now), (12, 9))

    def test_try_again_24h_and_none(self):
        now = datetime.datetime(2026, 12, 29, 21, 0)
        self.assertEqual(ca.parse_try_again("try again at 23:14", now),
                         (23, 14))
        self.assertIsNone(ca.parse_try_again("no limit here", now))

    def test_clock_rollover(self):
        now = datetime.datetime(2026, 12, 29, 23, 59, 30)
        ep = ca.clock_to_epoch(0, 5, 0, now)  # past today -> tomorrow
        self.assertEqual(
            datetime.datetime.fromtimestamp(ep),
            datetime.datetime(2026, 12, 30, 0, 5))
        ep = ca.clock_to_epoch(23, 59, 45, now)  # still upcoming today
        self.assertEqual(
            datetime.datetime.fromtimestamp(ep),
            datetime.datetime(2026, 12, 29, 23, 59, 45))

    def test_find_codex_reset(self):
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions")
            d = os.path.join(sess, "2026", "12", "29")
            make_rollout(d, td, 1700003600)
            self.assertEqual(ca.find_codex_reset(sess, td), 1700003600)
            # wrong cwd -> no match
            self.assertIsNone(ca.find_codex_reset(sess, "/somewhere/else"))
            # below cap -> no reset
            make_rollout(d, td, 1700003600, used=42.0)
            self.assertIsNone(ca.find_codex_reset(sess, td))
            # weekly (secondary) capped but 5h primary fine -> no trigger
            make_rollout(d, td, 1700003600, used=10.0, sec_used=100.0)
            self.assertIsNone(ca.find_codex_reset(sess, td))

    def test_find_codex_reset_min_mtime_binding(self):
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions")
            d = os.path.join(sess, "2026", "12", "29")
            path = make_rollout(d, td, 1700003600)
            old = time.time() - 3600
            os.utime(path, (old, old))  # touched before wrapper launch
            self.assertEqual(ca.find_codex_reset(sess, td), 1700003600)
            self.assertIsNone(
                ca.find_codex_reset(sess, td, min_mtime=time.time() - 60))

    def test_output_requires_usage_limit_context(self):
        import io
        import types
        with tempfile.TemporaryDirectory() as td:
            args = types.SimpleNamespace(
                min_delay_seconds=180, max_delay_seconds=600,
                no_notify=True, no_session_file=False, sessions_dir=td,
                control_file=os.path.join(td, "enabled"),
                no_control_file=False, message=None)
            w = ca.Wrapper(args)
            w.log_f = io.StringIO()
            w.scan_output("please try again at 11:14 PM. (quoted docs)")
            self.assertIsNone(w.pending)

    def test_random_delay_bounds(self):
        import types
        args = types.SimpleNamespace(min_delay_seconds=180,
                                     max_delay_seconds=600)
        w = ca.Wrapper(args)
        for _ in range(200):
            self.assertTrue(180 <= w.delay() <= 600)
        args.min_delay_seconds, args.max_delay_seconds = 600, 180  # swapped
        for _ in range(50):
            self.assertTrue(180 <= w.delay() <= 600)

    def test_config_message_live_refresh_and_cli_precedence(self):
        import io
        import types
        with tempfile.TemporaryDirectory() as td:
            control = os.path.join(td, "enabled")
            args = types.SimpleNamespace(
                min_delay_seconds=180, max_delay_seconds=600,
                no_notify=True, no_session_file=False, sessions_dir=td,
                control_file=control, no_control_file=False, message=None)
            w = ca.Wrapper(args)
            w.log_f = io.StringIO()
            self.assertEqual(w.message, "continue")  # no config yet
            with open(os.path.join(td, "config.json"), "w") as f:
                json.dump({"message": "keep going"}, f)
            w.refresh_message()
            self.assertEqual(w.message, "keep going")
            # CLI --message wins over config and never re-reads
            args.message = "cli wins"
            w2 = ca.Wrapper(args)
            w2.log_f = io.StringIO()
            self.assertEqual(w2.message, "cli wins")
            w2.refresh_message()
            self.assertEqual(w2.message, "cli wins")

    def test_classify_app_argv0(self):
        self.assertEqual(ca.classify_app("/x/bin/codex"), "codex")
        self.assertEqual(ca.classify_app("claude"), "claude")
        self.assertEqual(ca.classify_app("/home/u/.opencode/bin/opencode"),
                         "opencode-cli")
        self.assertEqual(ca.classify_app("/usr/lib/claude-desktop/claude-desktop"),
                         "claude-desktop")
        self.assertEqual(ca.classify_app("/opt/codex-app/codex-desktop"),
                         "codex-desktop")

    def test_per_app_config_gates_message_and_delays(self):
        import io
        import types
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            args = types.SimpleNamespace(
                min_delay_seconds=180, max_delay_seconds=600,
                no_notify=True, no_session_file=False, sessions_dir=td,
                control_file=os.path.join(td, "enabled"),
                no_control_file=False, message=None)
            w = ca.Wrapper(args)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            with open(cfg_path, "w") as f:
                json.dump({"message": "global", "apps": {
                    "codex": {"enabled": False, "message": "codex go",
                              "min_delay_seconds": 5, "max_delay_seconds": 9},
                    "claude": {"enabled": True}}}, f)
            w.refresh_enabled()
            self.assertFalse(w.enabled)          # app disabled by config
            w.refresh_message()
            self.assertEqual(w.message, "codex go")  # per-app message wins
            for _ in range(50):
                self.assertTrue(5 <= w.delay() <= 9)  # per-app delays
            with open(cfg_path, "w") as f:
                json.dump({"apps": {"codex": {"enabled": True}}}, f)
            w.refresh_enabled()
            self.assertTrue(w.enabled)

    def test_fire_time_reverification_skips_when_uncapped(self):
        import io
        import types
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions")
            d = os.path.join(sess, "2026", "12", "29")
            resets = int(time.time()) + 3600
            path = make_rollout(d, td, resets)
            args = types.SimpleNamespace(
                min_delay_seconds=1, max_delay_seconds=2,
                no_notify=True, no_session_file=False, sessions_dir=sess,
                control_file=os.path.join(td, "enabled"),
                no_control_file=False, message=None)
            w = ca.Wrapper(args)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            w.cwd = td  # cwd captured at construction (deleted-cwd safe)
            w.poll_sessions()
            self.assertIsNotNone(w.pending)
            self.assertTrue(w._still_capped("codex session file", resets))
            # session resumes: newest line now uncapped primary
            make_rollout(d, td, resets, used=3.0)
            self.assertFalse(w._still_capped("codex session file", resets))

    def _bare_wrapper(self, td):
        import io
        import types
        args = types.SimpleNamespace(
            min_delay_seconds=180, max_delay_seconds=600,
            no_notify=True, no_session_file=False, sessions_dir=td,
            control_file=os.path.join(td, "enabled"),
            no_control_file=False, message=None)
        w = ca.Wrapper(args)
        w.log_f = io.StringIO()
        return w

    def test_send_episode_suppression_and_budget(self):
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            self.assertTrue(w.episode_precheck(1_000_000, None, 1_000_100))
            w.record_send("codex session file", 1_000_000, 1_000_000)
            # same episode via session file again -> refused
            self.assertFalse(w.episode_precheck(1_000_000, None, 1_000_200))
            # same episode via output minute (+150s) -> refused (unified)
            self.assertFalse(w.episode_precheck(None, 1_000_150, 1_000_300))
            # next legit window -> allowed
            self.assertTrue(w.episode_precheck(2_000_000, None, 2_000_100))
            w.record_send("codex session file", 2_000_000, 2_000_000)
            # lifetime budget exhausted -> refused
            w.send_count = ca.MAX_SENDS_PER_RUN
            self.assertFalse(w.episode_precheck(3_000_000, None, 3_000_100))

    def test_output_lockout_blocks_reschedule(self):
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)

            def notice(dt):
                return ("You've hit your usage limit. try again at "
                        + dt.strftime("%-I:%M %p") + ".")

            t1 = datetime.datetime.now() + datetime.timedelta(hours=2)
            w.scan_output(notice(t1))
            self.assertIsNotNone(w.pending)
            fire, src, resets, ep, _fa = w.pending
            w.pending = None
            self.assertTrue(w.episode_precheck(resets, ep, fire))
            w.record_send(src, resets, ep)
            # new minute, different episode, but lockout active -> no send
            w.scan_output(notice(t1 + datetime.timedelta(hours=1)))
            self.assertIsNone(w.pending)
            # lockout cleared (e.g. uncapped observed) -> schedules again
            w.output_lockout_until = 0.0
            w.scan_output(notice(t1 + datetime.timedelta(hours=1, minutes=10)))
            self.assertIsNotNone(w.pending)

    def test_script_update_notified_once(self):
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            script = os.path.join(td, "continue-agent")
            with open(script, "w") as f:
                f.write("v1")
            w._script_path = script
            w._script_mtime = os.stat(script).st_mtime_ns
            self.assertFalse(w.check_script_updated())
            time.sleep(0.02)
            with open(script, "a") as f:
                f.write("v2")
            self.assertTrue(w.check_script_updated())
            self.assertFalse(w.check_script_updated())  # once only
            self.assertIn("updated on disk", w.log_f.getvalue())

    def test_task_complete_trigger_and_newest_stop(self):
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions")
            d = os.path.join(sess, "2026", "12", "29")
            # stopped at 97% by usage limit -> trigger via task_complete
            make_rollout(d, td, 1700003600, used=97.0,
                         task_error="usage_limit_exceeded")
            self.assertEqual(ca.find_codex_reset(sess, td), 1700003600)
            # latest turn ended fine -> not stopped (even though older
            # in-file usage error exists before the ok completion)
            make_rollout(d, td, 1700003600, used=97.0, task_error=None)
            self.assertIsNone(ca.find_codex_reset(sess, td))
            # newest matching user file uncapped -> stop, no fall-through
            p_old = make_rollout(d, td, 1700003600, used=100.0)
            p_new = os.path.join(
                d, "rollout-2026-12-29T01-00-00-newest.jsonl")
            with open(p_new, "w") as f:
                f.write(json.dumps({"type": "session_meta", "payload": {
                    "cwd": td, "thread_source": "user"}}) + "\n")
                f.write(json.dumps({"type": "event_msg", "payload": {
                    "rate_limits": {"primary": {
                        "used_percent": 3.0, "resets_at": 1700003600},
                        "secondary": None}}}) + "\n")
            old = time.time() - 100
            os.utime(p_old, (old, old))
            self.assertIsNone(ca.find_codex_reset(sess, td))

    def test_socket_deliver_logic(self):
        with tempfile.TemporaryDirectory() as td:
            path = make_rollout(os.path.join(td, "s"), td, 1700003600,
                                task_error="usage_limit_exceeded")
            threads = {
                "t-user": {"id": "t-user", "cwd": td,
                           "threadSource": "user", "parentThreadId": None,
                           "status": {"type": "systemError"},
                           "path": path},
                "t-sub": {"id": "t-sub", "cwd": td,
                          "threadSource": "subagent",
                          "parentThreadId": "t-user",
                          "status": {"type": "systemError"},
                          "path": path},
            }
            started = []

            def fake_call(method, params):
                if method == "thread/loaded/list":
                    return {"data": list(threads)}
                if method == "thread/read":
                    return {"thread": threads[params["threadId"]]}
                if method == "account/rateLimits/read":
                    return {"ordinaryUsageAllowed": False}
                if method == "turn/start":
                    started.append(params)
                    return {"turn": {"id": "turn1"}}
                raise AssertionError(method)

            # still limited -> retry-later, nothing started
            st, _ = ca.codex_socket_deliver(fake_call, td, "continue",
                                            1700003600)
            self.assertEqual(st, "limited")
            self.assertEqual(started, [])
            # allowed (explicit test) -> sent exactly once, no overrides
            st, detail = ca.codex_socket_deliver(
                fake_call, td, "continue", 1700003600, allow_early=True)
            self.assertEqual(st, "sent")
            self.assertEqual(detail, "t-user")
            self.assertEqual(len(started), 1)
            self.assertEqual(started[0]["clientUserMessageId"],
                             "continue-agent:t-user:1700003600")
            self.assertNotIn("model", started[0])
            self.assertEqual(started[0]["input"],
                             [{"type": "text", "text": "continue"}])
            # active thread -> "active", no turn/start called
            threads["t-user"]["status"] = {"type": "active"}
            started.clear()
            st, _ = ca.codex_socket_deliver(fake_call, td, "continue",
                                            1700003600, allow_early=True)
            self.assertEqual(st, "active")
            self.assertEqual(started, [])
            threads["t-user"]["status"] = {"type": "systemError"}

            def boom_call(method, params):
                if method == "turn/start":
                    raise TimeoutError("deadline")
                return fake_call(method, params)

            st, _ = ca.codex_socket_deliver(boom_call, td, "continue",
                                            1700003600, allow_early=True)
            self.assertEqual(st, "unknown")  # may have been accepted: no retry

            def rpc_call(method, params):
                if method == "turn/start":
                    raise ca.RpcError({"code": -32600, "message": "bad"})
                return fake_call(method, params)

            st, _ = ca.codex_socket_deliver(rpc_call, td, "continue",
                                            1700003600, allow_early=True)
            self.assertEqual(st, "not_sent_safe")  # explicit rejection only

    def test_terminal_reply_filter_and_app_gate(self):
        self.assertFalse(ca.is_user_keystroke(b"\x1b[I"))
        self.assertFalse(ca.is_user_keystroke(b"\x1b[O"))
        self.assertFalse(ca.is_user_keystroke(b"\x1b[1;5R"))
        self.assertFalse(ca.is_user_keystroke(b"\x1b[?62c"))
        self.assertTrue(ca.is_user_keystroke(b"a"))
        self.assertTrue(ca.is_user_keystroke(b"\r"))
        self.assertTrue(ca.is_user_keystroke(b"\x1b[Iabc"))
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            sess = os.path.join(td, "sessions")
            make_rollout(os.path.join(sess, "2026", "12", "29"), td,
                         int(time.time()) + 3600)
            w.app_kind = "claude"
            w.poll_sessions()
            self.assertIsNone(w.pending)  # Codex files never fire Claude

    def test_record_launch_caps_and_persists(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(25):
                ca.record_launch(td, ["codex", str(i)], "/work")
            with open(os.path.join(td, "launches.json")) as f:
                data = json.load(f)
            self.assertEqual(len(data), 20)
            self.assertEqual(data[-1]["argv"], ["codex", "24"])
            self.assertEqual(data[-1]["cwd"], "/work")


    def test_weekly_and_task_started_guards(self):
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions")
            d = os.path.join(sess, "2026", "12", "29")
            # weekly capped, primary fine, usage error -> not 5h trigger
            make_rollout(d, td, 1700003600, used=20.0, sec_used=100.0,
                         task_error="usage_limit_exceeded")
            self.assertIsNone(ca.find_codex_reset(sess, td))
            # usage stop, then a newer task_started (resumed) -> not stopped
            make_rollout(d, td, 1700003600, used=100.0,
                         task_error="usage_limit_exceeded")
            path = os.path.join(
                d, "rollout-2026-12-29T00-00-00-deadbeef.jsonl")
            with open(path, "a") as f:
                f.write(json.dumps({"type": "event_msg", "payload": {
                    "type": "task_started"}}) + "\n")
            self.assertIsNone(ca.find_codex_reset(sess, td))

    def test_usage_noreset_borrows_older_resets(self):
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions")
            d = os.path.join(sess, "2026", "12", "29")
            recent = int(time.time()) + 3600  # borrow requires near/future
            older = make_rollout(d, td, recent, used=100.0)
            old = time.time() - 100
            os.utime(older, (old, old))
            # newest: stopped by usage limit but primary has no resets_at
            newest = os.path.join(
                d, "rollout-2026-12-29T01-00-00-newest.jsonl")
            with open(newest, "w") as f:
                f.write(json.dumps({"type": "session_meta", "payload": {
                    "cwd": td, "thread_source": "user"}}) + "\n")
                f.write(json.dumps({"type": "event_msg", "payload": {
                    "rate_limits": {"primary": {"used_percent": 97.0},
                                    "secondary": None}}}) + "\n")
                f.write(json.dumps({"type": "event_msg", "payload": {
                    "type": "task_complete",
                    "error": {"codex_error_info":
                              "usage_limit_exceeded"}}}) + "\n")
            self.assertEqual(ca.find_codex_reset(sess, td), recent)

    def test_claude_notice_pattern_and_tail_rule(self):
        hit = ca.parse_try_again(
            "You've hit your session limit · resets 3:45pm",
            require_context=True, app="claude")
        self.assertEqual(hit, (15, 45))
        quoted = ("usage limit try again at 11:14 PM\n" + "x" * 600)
        self.assertIsNone(ca.parse_try_again(quoted, require_context=True,
                                             app="codex"))


    def test_corrupt_config_keeps_last_good(self):
        import io
        import types
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            with open(cfg_path, "w") as f:
                json.dump({"apps": {"codex": {"enabled": False}}}, f)
            args = types.SimpleNamespace(
                min_delay_seconds=180, max_delay_seconds=600,
                no_notify=True, no_session_file=False, sessions_dir=td,
                control_file=os.path.join(td, "enabled"),
                no_control_file=False, message=None)
            w = ca.Wrapper(args)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            self.assertTrue(ca.app_enabled(w._read_cfg(), "codex") is False)
            with open(cfg_path, "w") as f:
                f.write("{not json")
            # corrupt: last-good (codex disabled) retained, not defaults
            self.assertFalse(ca.app_enabled(w._read_cfg(), "codex"))

    def test_output_redraw_does_not_double_fire(self):
        import io
        import types
        with tempfile.TemporaryDirectory() as td:
            args = types.SimpleNamespace(
                min_delay_seconds=180, max_delay_seconds=600,
                no_notify=True, no_session_file=False,
                sessions_dir=td,
                control_file=os.path.join(td, "enabled"),
                no_control_file=False)
            w = ca.Wrapper(args)
            w.log_f = io.StringIO()
            when = (datetime.datetime.now()
                    + datetime.timedelta(hours=2)).strftime("%-I:%M %p")
            w.scan_output(
                f"You've hit your usage limit. try again at {when}.")
            first = w.pending
            self.assertIsNotNone(first)
            w.scan_output(f"try again at {when}.")  # TUI redraw of same notice
            self.assertEqual(w.pending, first)

    def test_parse_clock_ranges(self):
        import argparse
        for bad in ("25:00", "12:60", "23:59:60", "24:00"):
            with self.assertRaises(argparse.ArgumentTypeError):
                ca.parse_clock(bad)
        self.assertEqual(ca.parse_clock("23:59:58"), (23, 59, 58, True))

    def test_ansi_osc_st_terminator(self):
        self.assertEqual(ca.ANSI_RE.sub("", "\x1b]0;title\x1b\\hello\r"),
                         "hello")

    def test_claude_still_limited_skips_metadata_and_requires_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            proj = os.path.join(td, "projects", "p")
            os.makedirs(proj)

            def write(name, entries):
                with open(os.path.join(proj, name), "w") as f:
                    for e in entries:
                        f.write(json.dumps(e) + "\n")

            limit = {"type": "assistant", "cwd": td,
                     "isApiErrorMessage": True,
                     "message": {"content": "session limit reached"}}
            meta = {"type": "queue-operation", "cwd": td}
            write("a.jsonl", [limit, meta])
            # metadata after the limit error must not hide it (H1)
            self.assertTrue(ca._claude_still_limited(td, projects=os.path.join(td, "projects")))
            # resumed: newest conversational entry is normal -> False
            write("a.jsonl", [limit, {"type": "assistant", "cwd": td,
                                      "message": {"content": "working"}}])
            self.assertFalse(ca._claude_still_limited(td, projects=os.path.join(td, "projects")))
            # cwd-less/newest-other-cwd files never decide (M10)
            write("a.jsonl", [{"type": "assistant",
                               "message": {"content": "hi"}}])
            self.assertTrue(ca._claude_still_limited(td, projects=os.path.join(td, "projects")))
            write("a.jsonl", [{"type": "assistant", "cwd": "/elsewhere",
                               "message": {"content": "hi"}}])
            self.assertTrue(ca._claude_still_limited(td, projects=os.path.join(td, "projects")))

    def test_usage_noreset_propagates_without_borrow(self):
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions")
            d = os.path.join(sess, "2026", "12", "29")
            os.makedirs(d)
            path = os.path.join(d, "rollout-2026-12-29T02-00-00-only.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps({"type": "session_meta", "payload": {
                    "cwd": td, "thread_source": "user"}}) + "\n")
                f.write(json.dumps({"type": "event_msg", "payload": {
                    "type": "task_complete",
                    "error": {"codex_error_info":
                              "usage_limit_exceeded"}}}) + "\n")
            got = ca.find_codex_reset(sess, td)
            self.assertTrue(str(got).startswith(ca.USAGE_NORESET))

    def test_socket_rpc_error_on_list_is_retry_not_unknown(self):
        def call(method, params):
            raise ca.RpcError({"code": -32000, "message": "boom"})

        status, _ = ca.codex_socket_deliver(
            call, "/w", "continue", 1700000000)
        self.assertEqual(status, "retry")

        def call404(method, params):
            raise ca.RpcError({"code": -32601, "message": "not found"})

        status, _ = ca.codex_socket_deliver(
            call404, "/w", "continue", 1700000000)
        self.assertEqual(status, "not_sent_safe")

    def test_mouse_and_split_replies_not_keystrokes(self):
        self.assertFalse(ca.is_user_keystroke(b"\x1b[<0;10;20M"))
        self.assertFalse(ca.is_user_keystroke(b"\x1b[<65;10;20m"))
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            self.assertEqual(w._filter_input(b"\x1b[<0;1"), b"")
            self.assertEqual(
                w._filter_input(b"0;20Mhello"), b"hello")

    def test_app_delays_clamp_and_min_alone(self):
        cfg = {"apps": {"codex": {"min_delay_seconds": 900}}}
        self.assertEqual(ca.app_delays(cfg, "codex", 180, 600), (900, 900))
        cfg = {"apps": {"codex": {"min_delay_seconds": -5,
                                  "max_delay_seconds": -1}}}
        self.assertEqual(ca.app_delays(cfg, "codex", 180, 600), (0, 0))
        cfg = {"apps": {"codex": {"min_delay_seconds": True}}}
        self.assertEqual(ca.app_delays(cfg, "codex", 180, 600), (180, 600))

    def test_targets_list_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            with open(os.path.join(td, "targets.json"), "w") as f:
                json.dump([1, 2, 3], f)
            self.assertTrue(w._window_armed())

    def test_corrupt_config_at_startup_fails_closed(self):
        import types
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "config.json"), "w") as f:
                f.write("{not json")
            args = types.SimpleNamespace(
                min_delay_seconds=180, max_delay_seconds=600,
                no_notify=True, no_session_file=False, sessions_dir=td,
                control_file=os.path.join(td, "enabled"),
                no_control_file=False, message=None)
            w = ca.Wrapper(args)
            self.assertFalse(ca.app_enabled(w._read_cfg(), "codex"))

    def test_draft_blocks_pty_send_and_aborted_no_awaiting(self):
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            master, slave = os.openpty()
            try:
                w.master = master
                w._note_input(b"hel")
                self.assertEqual(w._draft, 3)
                self.assertFalse(
                    w._pty_send("codex session file", 1700000000, 1700000000))
                self.assertEqual(bytes(w._to_child), b"")
                self.assertIsNone(w.awaiting)  # aborted: no resume check
                w.record_send("codex session file", 1700000000,
                              1700000000, sent=True)
                self.assertIsNotNone(w.awaiting)
                w._note_input(b"\r")  # Enter submits draft -> cleared
                w._to_child.clear()
                self.assertTrue(
                    w._pty_send("output 'try again at'", None, 42))
                # flushed straight to the pty (queue drained)
                r, _, _ = select.select([master], [], [], 1)
                self.assertTrue(r)
                self.assertEqual(os.read(master, 100), b"continue")
            finally:
                os.close(master)
                os.close(slave)

    def test_draft_dropped_after_six_defers(self):
        # H2: a real draft surviving 6 defers must DROP the send,
        # never append 'continue'+Enter to the user's text.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            master, slave = os.openpty()
            try:
                w.master = master
                w._note_input(b"x" * 22)
                for _ in range(6):
                    self.assertFalse(w._pty_send(
                        "codex session file", 1700000000, 1700000000))
                    self.assertIsNotNone(w.pending)  # deferred retry
                    w.pending = None  # fire consumed it, as run() does
                self.assertFalse(w._pty_send(
                    "codex session file", 1700000000, 1700000000))
                self.assertIsNone(w.pending)  # dropped, not re-deferred
                self.assertIsNone(w._submit_at)
                self.assertEqual(bytes(w._to_child), b"")
                self.assertEqual(w._draft, 22)  # user text untouched
                self.assertIn("dropped send", w.log_f.getvalue())
                self.assertFalse(w.episode_precheck(
                    1700000000, None, 1700000100))  # episode consumed
            finally:
                os.close(master)
                os.close(slave)

    def test_aborted_submit_counts_message_as_draft(self):
        # L4: a cancelled submit leaves 'continue' in the input box.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w._submit_at = time.time() + 0.3
            w.cancel("user input", user=True)
            self.assertIsNone(w._submit_at)
            self.assertEqual(w._draft, len("continue"))

    def test_at_rearm_after_early_cancel(self):
        # M4: typing early cancels the pending --at entry but
        # refresh_enabled re-arms it; near-fire cancels stick.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            fire = time.time() + 3600
            w._at_fire = fire
            self.assertTrue(w.schedule(fire, "--at clock time"))
            w.cancel("user input", user=True)
            self.assertIsNone(w.pending)
            self.assertEqual(w._at_fire, fire)  # survives cancel
            w.refresh_enabled()  # unchanged-enabled poll tick
            self.assertIsNotNone(w.pending)
            self.assertEqual(w.pending[1], "--at clock time")
            near = time.time() + 30
            w._at_fire = near
            w.pending = None
            self.assertTrue(w.schedule(near, "--at clock time"))
            w.cancel("user input", user=True)
            w.refresh_enabled()
            self.assertIsNone(w.pending)  # near-fire cancel sticks
            self.assertIsNone(w._at_fire)

    def test_noreset_blocked_until_resumed(self):
        # M2: a failed NORESET send must not loop hourly on new stop
        # keys; re-arm only after the session shows resumed/uncapped.
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            w.cwd = td
            s1, s2 = f"{ca.USAGE_NORESET}:111", f"{ca.USAGE_NORESET}:222"
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=s1):
                w.poll_sessions()
            self.assertIsNotNone(w.pending)
            w.pending = None
            w.record_send("codex session file", s1, 999.0)
            self.assertTrue(w._noreset_blocked)
            w._last_noreset_send = 0.0  # lockout aged out: latch remains
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=s2):
                w.poll_sessions()
            self.assertIsNone(w.pending)  # new stop key: still blocked
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=None), \
                    mock.patch.object(ca, "find_codex_resumed",
                                      return_value=True):
                w.poll_sessions()  # resumed evidence clears latch
            self.assertFalse(w._noreset_blocked)
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=s2):
                w.poll_sessions()
            self.assertIsNotNone(w.pending)

    def test_foreign_codex_same_cwd_fake_proc(self):
        # H1: unwrapped Codex in same cwd (outside own child tree)
        # makes cwd matching ambiguous; own child/descendants don't.
        with tempfile.TemporaryDirectory() as td:
            proc = os.path.join(td, "proc")

            def fake_pid(pid, ppid, comm, cwd_target):
                d = os.path.join(proc, str(pid))
                os.makedirs(d)
                with open(os.path.join(d, "stat"), "w") as f:
                    f.write(f"{pid} ({comm}) S {ppid} {pid} 0 0\n")
                with open(os.path.join(d, "cmdline"), "wb") as f:
                    f.write(comm.encode() + b"\0--yolo\0")
                os.symlink(cwd_target, os.path.join(d, "cwd"))

            fake_pid(222, 111, "codex", td)          # own child
            fake_pid(333, 222, "codex", td)          # child's kid
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            w.cwd = td
            w.child_pid = 222
            # GUI cwd means nothing; `e` is the headless exec alias
            fake_pid(334, 1, "/opt/codex-desktop/codex-desktop", td)
            fake_pid(335, 1, "codex\0e", td)
            self.assertFalse(w._foreign_codex_same_cwd(proc_root=proc))
            fake_pid(444, 111, "codex", td)          # unwrapped peer
            self.assertTrue(w._foreign_codex_same_cwd(proc_root=proc))

    def test_poll_sessions_blocked_by_foreign_peer(self):
        # H1: with an unwrapped peer, session-file scheduling is off
        # even though the peer is invisible in instances/.
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            w.cwd = td
            with mock.patch.object(
                    ca, "find_codex_reset",
                    return_value=1700003600), \
                    mock.patch.object(w, "_foreign_codex_same_cwd",
                                      return_value=True):
                w.poll_sessions()
            self.assertIsNone(w.pending)

    def test_bad_rollout_field_types_do_not_crash(self):
        # H3: ISO-string resets_at / non-numeric used_percent must
        # parse defensively (sentinel), never raise out of the relay.
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions")
            make_rollout(os.path.join(sess, "d"), td,
                         "2026-12-29T05:00:00Z", used="100",
                         task_error="usage_limit_exceeded")
            got = ca.find_codex_reset(sess, td)
            self.assertTrue(str(got).startswith(ca.USAGE_NORESET))
            make_rollout(os.path.join(sess, "d"), td,
                         {"bad": 1}, used={"bad": 1},
                         task_error="usage_limit_exceeded")
            got = ca.find_codex_reset(sess, td)
            self.assertTrue(str(got).startswith(ca.USAGE_NORESET))

    def test_parser_blowup_never_kills_scan_or_firecheck(self):
        # H3: even if find_codex_reset were to raise, scan_output and
        # _still_capped must swallow it (skip), not kill the child.
        import io
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            w.cwd = td
            with mock.patch.object(ca, "find_codex_reset",
                                   side_effect=RuntimeError("boom")):
                self.assertFalse(
                    w._still_capped("codex session file", 1700003600))
                t = datetime.datetime.now() + datetime.timedelta(hours=2)
                w.scan_output("usage limit. try again at "
                              + t.strftime("%-I:%M %p") + ".")
            self.assertIsNone(w.pending)

    def test_claude_ordinary_limit_mention_not_limited(self):
        # H4: ordinary reply text mentioning a usage limit is not an
        # API limit error.
        with tempfile.TemporaryDirectory() as td:
            proj = os.path.join(td, "projects", "p")
            os.makedirs(proj)
            with open(os.path.join(proj, "a.jsonl"), "w") as f:
                f.write(json.dumps(
                    {"type": "assistant", "cwd": td, "message": {
                        "content": "Docs say: the usage limit resets "
                                   "at 9pm. Done."}}) + "\n")
            self.assertFalse(ca._claude_still_limited(
                td, projects=os.path.join(td, "projects")))

    def test_socket_cli_search_excludes_gui_thread(self):
        # M1: cwd search (no thread_id) must not start a GUI thread;
        # explicit thread_id delivery to that thread still works.
        with tempfile.TemporaryDirectory() as td:
            path = make_rollout(os.path.join(td, "s"), td, 1700003600,
                                task_error="usage_limit_exceeded")
            threads = {"t-gui": {
                "id": "t-gui", "cwd": td, "threadSource": "user",
                "parentThreadId": None, "originator": "Codex Desktop",
                "status": {"type": "systemError"}, "path": path}}
            started = []

            def fake_call(method, params):
                if method == "thread/loaded/list":
                    return {"data": list(threads)}
                if method == "thread/read":
                    return {"thread": threads[params["threadId"]]}
                if method == "account/rateLimits/read":
                    return {"ordinaryUsageAllowed": True}
                if method == "turn/start":
                    started.append(params)
                    return {"turn": {"id": "turn1"}}
                raise AssertionError(method)

            st, _ = ca.codex_socket_deliver(
                fake_call, td, "continue", 1700003600, allow_early=True)
            self.assertEqual(st, "not_sent_safe")  # GUI thread excluded
            self.assertEqual(started, [])
            st, detail = ca.codex_socket_deliver(
                fake_call, td, "continue", 1700003600, allow_early=True,
                thread_id="t-gui")
            self.assertEqual(st, "sent")
            self.assertEqual(detail, "t-gui")
            self.assertEqual(len(started), 1)

    def test_global_delay_one_sided_clamps(self):
        # L1: --min-delay-seconds 900 alone gives 900, not 600-900.
        import types
        with tempfile.TemporaryDirectory() as td:
            def mk(lo, hi):
                args = types.SimpleNamespace(
                    min_delay_seconds=lo, max_delay_seconds=hi,
                    no_notify=True, no_session_file=False,
                    sessions_dir=td,
                    control_file=os.path.join(td, "enabled"),
                    no_control_file=False, message=None)
                return ca.Wrapper(args)
            self.assertEqual(mk(900, None).delay(), 900)
            self.assertEqual(mk(None, 60).delay(), 60)
            self.assertTrue(180 <= mk(None, None).delay() <= 600)
            self.assertTrue(180 <= mk(600, 180).delay() <= 600)

    def test_scan_output_far_future_same_day_rejected(self):
        # L2: a same-day clock time >5h out is not a live 5h stop.
        # Clock frozen at 00:30 so the branch is hit deterministically.
        import io
        import unittest.mock as mock

        class FrozenDT(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 30, 0, 30, 0)

        epoch = datetime.datetime(2026, 12, 30, 0, 30, 0).timestamp()
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.app_kind = "claude"
            with mock.patch.object(ca.datetime, "datetime", FrozenDT), \
                    mock.patch("time.time", return_value=epoch):
                w.scan_output("session limit reached; resets 11:00 PM")
                self.assertIsNone(w.pending)
                # control: +2h same-day notice schedules normally
                w.scan_output("session limit reached; resets 2:30 AM")
                self.assertIsNotNone(w.pending)

    def test_custom_control_file_keeps_default_instance_dir(self):
        # L3: instances/ always in the default state dir.
        import types
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            xdg = os.path.join(td, "xdg")
            args = types.SimpleNamespace(
                min_delay_seconds=None, max_delay_seconds=None,
                no_notify=True, no_session_file=False, sessions_dir=td,
                control_file=os.path.join(td, "custom", "enabled"),
                no_control_file=False, message=None)
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": xdg}):
                w = ca.Wrapper(args)
            self.assertEqual(
                w.instance_path,
                os.path.join(xdg, "continue-agent", "instances",
                             f"{os.getpid()}.json"))
            # B4: also published under the custom control dir so a
            # tray on that state dir can see the wrapper.
            _custom = os.path.join(td, "custom", "instances",
                                   f"{os.getpid()}.json")
            self.assertIn(_custom, w.instance_paths)
            w.write_instance()
            self.assertTrue(os.path.exists(w.instance_path))
            self.assertTrue(os.path.exists(_custom))
            w._remove_instances()
            self.assertFalse(os.path.exists(w.instance_path))
            self.assertFalse(os.path.exists(_custom))

    def test_record_launch_private_permissions(self):
        # S3 + B3: files 0600 everywhere; chmod 0700 ONLY on the
        # default state dir, never on a custom control-file parent.
        import stat
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "state")
            os.makedirs(state)
            os.chmod(state, 0o755)
            ca.record_launch(state, ["codex", "--yolo"], td)
            self.assertEqual(
                stat.S_IMODE(os.stat(state).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(
                os.stat(os.path.join(state, "launches.json")).st_mode),
                0o600)
            self.assertEqual(stat.S_IMODE(
                os.stat(os.path.join(state, ".launches.lock")).st_mode),
                0o600)
            xdg = os.path.join(td, "xdg")
            dstate = os.path.join(xdg, "continue-agent")
            os.makedirs(dstate)
            os.chmod(dstate, 0o755)
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": xdg}):
                ca.record_launch(dstate, ["codex"], td)
            self.assertEqual(
                stat.S_IMODE(os.stat(dstate).st_mode), 0o700)

    def test_at_earlier_real_fire_replaces_at_pending(self):
        # B2: --at 6h out must not block a real resume in 1h; --at
        # re-arms afterwards. A LATER fire is refused as before.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            now = time.time()
            at_fire = now + 21600
            w._at_fire = at_fire
            self.assertTrue(w.schedule(at_fire, "--at clock time"))
            self.assertFalse(w.schedule(
                now + 30000, "output 'try again at'", resets=None))
            self.assertEqual(w.pending[1], "--at clock time")
            self.assertTrue(w.schedule(
                now + 3600, "codex session file", force=True,
                resets=now + 1800))
            self.assertEqual(w.pending[1], "codex session file")
            self.assertEqual(w._at_fire, at_fire)  # survives replace
            w.pending = None  # real fire consumed: --at re-arms
            w.refresh_enabled()
            self.assertIsNotNone(w.pending)
            self.assertEqual(w.pending[1], "--at clock time")

    def test_at_rearm_with_no_control_file(self):
        # N4: --no-control-file must not lose --at on first keystroke.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.no_control = True
            fire = time.time() + 3600
            w._at_fire = fire
            self.assertTrue(w.schedule(fire, "--at clock time"))
            w.cancel("user input", user=True)
            self.assertIsNone(w.pending)
            w.refresh_enabled()
            self.assertIsNotNone(w.pending)
            self.assertEqual(w.pending[1], "--at clock time")

    def test_single_char_draft_does_not_block_send(self):
        # N1: a lone approval keypress ('y') is not a draft.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            master, slave = os.openpty()
            try:
                w.master = master
                w._note_input(b"y")
                self.assertEqual(w._draft, 0)  # lone key: pending only
                self.assertTrue(
                    w._pty_send("output 'try again at'", None, 42))
                self.assertEqual(w._draft, 0)  # consumed by our Enter
            finally:
                os.close(master)
                os.close(slave)

    def test_foreign_excludes_daemons_and_exec(self):
        # B1: `codex app-server` / `codex --yolo exec` in same cwd are
        # not peer sessions; a plain interactive codex is.
        with tempfile.TemporaryDirectory() as td:
            proc = os.path.join(td, "proc")

            def fake_pid(pid, ppid, argv):
                d = os.path.join(proc, str(pid))
                os.makedirs(d)
                with open(os.path.join(d, "stat"), "w") as f:
                    f.write(f"{pid} (codex) S {ppid} {pid} 0 0\n")
                with open(os.path.join(d, "cmdline"), "wb") as f:
                    f.write(b"\0".join(a.encode() for a in argv) + b"\0")
                os.symlink(td, os.path.join(d, "cwd"))

            fake_pid(222, 111, ["codex"])
            fake_pid(555, 111, ["codex", "app-server"])
            fake_pid(666, 111, ["codex", "--yolo", "exec"])
            fake_pid(888, 111, ["codex", "mcp-server"])
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            w.cwd = td
            w.child_pid = 222
            self.assertFalse(w._foreign_codex_same_cwd(proc_root=proc))
            fake_pid(777, 111, ["codex", "--yolo"])
            self.assertTrue(w._foreign_codex_same_cwd(proc_root=proc))

    def test_noreset_latch_real_rollout_task_started(self):
        # N2/N7: real rollout files. A task_started (failing turn in
        # progress) must NOT clear the latch; a non-limit completion
        # must.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            w.cwd = td
            path = os.path.join(td, "rollout-2026-12-30T00-00-00-x.jsonl")
            stop_ts = datetime.datetime.fromtimestamp(
                time.time(), datetime.timezone.utc).isoformat()
            lines = [
                {"type": "session_meta", "payload": {
                    "cwd": td, "thread_source": "user"}},
                {"type": "event_msg", "payload": {"rate_limits": {
                    "primary": {"used_percent": 100.0,
                                "window_minutes": 300},
                    "secondary": None}}},
                {"type": "event_msg", "payload": {
                    "type": "task_complete",
                    "error": {"codex_error_info":
                              "usage_limit_exceeded"}},
                 "timestamp": stop_ts},
            ]
            with open(path, "w") as f:
                for ln in lines:
                    f.write(json.dumps(ln) + "\n")
            w.poll_sessions()
            self.assertIsNotNone(w.pending)
            sentinel = w.pending[2]
            self.assertTrue(str(sentinel).startswith(ca.USAGE_NORESET))
            w.pending = None
            w.record_send("codex session file", sentinel, 1.0)
            self.assertTrue(w._noreset_blocked)
            # failing turn starts: resets None, but latch must hold
            with open(path, "a") as f:
                f.write(json.dumps({"type": "event_msg", "payload": {
                    "type": "task_started"}}) + "\n")
            w.poll_sessions()
            self.assertTrue(w._noreset_blocked)
            # turn ends without a limit error: resumed evidence clears
            with open(path, "a") as f:
                f.write(json.dumps({"type": "event_msg", "payload": {
                    "type": "task_complete", "error": None}}) + "\n")
            w.poll_sessions()
            self.assertFalse(w._noreset_blocked)

    def test_epoch_or_none_rejects_nonfinite(self):
        # H3 nit: NaN/inf/1e999 must not raise.
        self.assertIsNone(ca._epoch_or_none(float("inf")))
        self.assertIsNone(ca._epoch_or_none(float("nan")))
        self.assertIsNone(ca._epoch_or_none("1e999"))
        self.assertEqual(ca._epoch_or_none("1700003600"), 1700003600)

    def test_approval_keys_do_not_accumulate(self):
        # R3-1: prompt+Enter, then isolated y/1/y approvals (seconds
        # apart) must not become a draft; a quick burst must.
        import io
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            clock = iter([100.0, 100.5, 105.0, 110.0, 110.3, 110.5])
            with mock.patch("time.monotonic",
                            side_effect=lambda: next(clock)):
                w._note_input(b"hello\r")     # 100.0 submitted prompt
                self.assertEqual(w._draft, 0)
                w._note_input(b"y")           # 100.5 approval: pending
                w._note_input(b"1")           # 105.0 expired, pending
                w._note_input(b"y")           # 110.0 expired, pending
                self.assertEqual(w._draft, 0)
                w._note_input(b"a")           # 110.3 burst: counts both
                self.assertEqual(w._draft, 2)
                w._note_input(b"b")           # 110.5 continuation
                self.assertEqual(w._draft, 3)

    def test_at_fire_verifies_still_stopped(self):
        # R4-1/R4-2: real sends keep _at_fire (an early NORESET guess
        # may have failed); at fire time --at sends only if the
        # session file still shows this limit stop.
        import io
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            w.cwd = td
            now = time.time()
            w._at_reset = now - 300
            w._at_fire = now + 3600
            w.record_send("codex session file", now + 1800, now + 1800)
            self.assertEqual(w._at_fire, now + 3600)  # kept
            # None + positive resumed evidence -> skip (R5-R1)
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=None), \
                    mock.patch.object(ca, "find_codex_resumed",
                                      return_value=True):
                self.assertFalse(w._still_capped("--at clock time", None))
            # None + no evidence (pre-launch rollout) -> send
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=None), \
                    mock.patch.object(ca, "find_codex_resumed",
                                      return_value=False):
                self.assertTrue(w._still_capped("--at clock time", None))
            # shared cwd: a peer's rollout must not veto --at
            with mock.patch.object(w, "_ambiguous_codex_cwd",
                                   return_value=True), \
                    mock.patch.object(ca, "find_codex_reset",
                                      return_value=None), \
                    mock.patch.object(ca, "find_codex_resumed",
                                      return_value=True):
                self.assertTrue(w._still_capped("--at clock time", None))
            with mock.patch.object(
                    ca, "find_codex_reset",
                    return_value=f"{ca.USAGE_NORESET}:1"):
                self.assertTrue(w._still_capped("--at clock time", None))
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=w._at_reset + 120):
                self.assertTrue(w._still_capped("--at clock time", None))
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=w._at_reset + 20000):
                self.assertFalse(w._still_capped("--at clock time", None))
            w.app_kind = "claude"
            with mock.patch.object(ca, "_claude_still_limited",
                                   return_value=False):
                self.assertFalse(w._still_capped("--at clock time", None))
            with mock.patch.object(ca, "_claude_still_limited",
                                   return_value=True):
                self.assertTrue(w._still_capped("--at clock time", None))
            # R5-R3: already sent for this exact reset -> no 2nd send
            w2 = self._bare_wrapper(td)
            w2.app_kind = "codex"
            w2.cwd = td
            w2._at_reset = now - 300
            w2.record_send("codex session file", now - 300, now - 300)
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=now - 300):
                self.assertFalse(w2._still_capped("--at clock time", None))
            # R6-1: a failed NORESET guess near the reset, and an
            # aborted (sent=False) outcome, must NOT block --at.
            w3 = self._bare_wrapper(td)
            w3.app_kind = "codex"
            w3.cwd = td
            w3._at_reset = now - 300
            w3.record_send("codex session file",
                           f"{ca.USAGE_NORESET}:1", now - 300)
            with mock.patch.object(
                    ca, "find_codex_reset",
                    return_value=f"{ca.USAGE_NORESET}:2"):
                self.assertTrue(w3._still_capped("--at clock time", None))
            w4 = self._bare_wrapper(td)
            w4.app_kind = "codex"
            w4.cwd = td
            w4._at_reset = now - 300
            w4.record_send("codex session file", now - 300, now - 300,
                           sent=False)
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=now - 300):
                self.assertTrue(w4._still_capped("--at clock time", None))

    def test_at_precheck_and_recording_gates(self):
        # R7-1/R7-2: successful output sends (no numeric cur) and
        # 'unknown' socket outcomes count against a later --at;
        # NORESET guesses and aborted outcomes do not, at either
        # _still_capped or episode_precheck.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            w.cwd = td
            minute = 1700000000
            w._at_reset = minute + 59
            w.record_send("output 'try again at'", None, minute)
            self.assertFalse(w._still_capped("--at clock time", None))
            self.assertFalse(w.episode_precheck(
                None, None, minute + 400, source="--at clock time"))
            # unknown socket outcome counts; ambiguous does not
            w2 = self._bare_wrapper(td)
            w2.app_kind = "codex"
            w2.cwd = td
            w2._at_reset = minute
            w2.record_send("codex session file", minute, minute,
                           sent=False, unknown=True)
            self.assertFalse(w2._still_capped("--at clock time", None))
            w3 = self._bare_wrapper(td)
            w3.app_kind = "codex"
            w3.cwd = td
            w3._at_reset = minute
            w3.record_send("codex session file", minute, minute,
                           sent=False, unknown=False)
            self.assertTrue(w3.episode_precheck(
                None, None, minute + 400, source="--at clock time"))
            # NORESET guess 150s before the --at reset: precheck passes
            w4 = self._bare_wrapper(td)
            w4._at_reset = minute
            w4.record_send("codex session file",
                           f"{ca.USAGE_NORESET}:1", minute + 150)
            # fire 150s after the guess: inside the old 180s window,
            # so a fire-time-matching precheck would wrongly block
            self.assertTrue(w4.episode_precheck(
                None, None, minute + 300, source="--at clock time"))

    def test_at_near_fire_survives_consumed_pending(self):
        # R7-2: a pending slot consumed by an earlier attempt must
        # not be misread as a user cancel near the --at time.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w._at_fire = time.time() + 60
            w._rearm_at()  # pending was consumed, never cancelled
            self.assertIsNotNone(w.pending)
            self.assertEqual(w.pending[1], "--at clock time")
            w.cancel("user input", user=True)  # REAL cancel near fire: sticks
            w._rearm_at()
            self.assertIsNone(w.pending)
            self.assertIsNone(w._at_fire)

    def test_user_cancel_other_fire_drops_near_at(self):
        # R8-1: typing cancels whatever fire is pending; a --at
        # under 120s away must not re-arm into the user's prompt.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            now = time.time()
            w._at_fire = now + 100
            self.assertTrue(w.schedule(
                now + 300, "output 'try again at'", resets=None))
            w.cancel("user input", user=True)
            w._rearm_at()
            self.assertIsNone(w.pending)
            self.assertIsNone(w._at_fire)

    def test_socket_sentinel_blocks_at_pty_guess_exempt(self):
        # R8-2: socket sends (post-reset, usage allowed) count
        # against --at even with a sentinel resets; pty NORESET
        # guesses remain exempt.
        import io
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            w.cwd = td
            w._at_reset = time.time() - 60
            w.record_send("codex session file",
                          f"{ca.USAGE_NORESET}:1", time.time(),
                          via_socket=True)
            self.assertFalse(w._still_capped("--at clock time", None))
            self.assertFalse(w.episode_precheck(
                None, None, time.time() + 400, source="--at clock time"))
            w2 = self._bare_wrapper(td)
            w2.app_kind = "codex"
            w2.cwd = td
            w2._at_reset = time.time() - 60
            w2.record_send("codex session file",
                           f"{ca.USAGE_NORESET}:1", time.time())
            with mock.patch.object(
                    ca, "find_codex_reset",
                    return_value=f"{ca.USAGE_NORESET}:2"):
                self.assertTrue(w2._still_capped("--at clock time", None))

    def test_finish_sock_job_unknown_counts_reset(self):
        # R8-3/4: 'unknown' outcomes (incl. user-cancelled mid-flight)
        # count their reset + socket time against a later --at.
        import io
        import threading
        import types
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()

            def job(cancelled):
                return {"thread": types.SimpleNamespace(
                            is_alive=lambda: False),
                        "box": {"v": ("unknown", "x")},
                        "src": "codex session file",
                        "resets": 1700003600, "ep": 1700003600,
                        "episode": None, "first_attempt": time.time(),
                        "cancelled": cancelled,
                        "cancel_event": threading.Event()}

            w._sock_job = job(cancelled=False)
            self.assertTrue(w._finish_sock_job())
            self.assertIn(1700003600, w._sent_resets_numeric)
            self.assertEqual(len(w._socket_send_times), 1)
            w._sock_job = job(cancelled=True)
            self.assertTrue(w._finish_sock_job())
            self.assertEqual(len(w._socket_send_times), 2)

    def test_finish_sock_job_sent_counts_socket_time(self):
        # R8-2 mutant: the real 'sent' path must timestamp the
        # socket send even for a sentinel resets.
        import io
        import threading
        import types
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w._sock_job = {
                "thread": types.SimpleNamespace(is_alive=lambda: False),
                "box": {"v": ("sent", "tid1")},
                "src": "codex session file",
                "resets": f"{ca.USAGE_NORESET}:1", "ep": time.time(),
                "episode": None, "first_attempt": time.time(),
                "cancelled": False, "cancel_event": threading.Event()}
            self.assertTrue(w._finish_sock_job())
            self.assertEqual(len(w._socket_send_times), 1)
            self.assertEqual(w._sent_resets_numeric, [])

    def test_user_cancel_no_pending_slot_drops_near_at(self):
        # R8-1 mutant: typing with NO pending fire (e.g. mid socket
        # delivery) still counts as a user cancel for a near --at.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w._at_fire = time.time() + 100
            w.cancel("user input", user=True)
            w._rearm_at()
            self.assertIsNone(w._at_fire)
            self.assertIsNone(w.pending)

    def test_stale_cancel_flag_cleared_by_newer_fire(self):
        # R9-low: typing far from --at sets the flag; a newer output
        # fire supersedes it; if that fire is consumed without
        # sending near --at time, --at must still fire.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            now = time.time()
            w._at_fire = now + 100
            self.assertTrue(w.schedule(
                now + 300, "output 'try again at'", resets=None))
            w.cancel("user input", user=True)
            self.assertTrue(w._at_cancelled)
            self.assertTrue(w.schedule(
                now + 300, "output 'try again at'", resets=None))
            w._rearm_at()  # non---at pending: stale flag cleared
            self.assertFalse(w._at_cancelled)
            w.pending = None  # consumed without sending
            w._rearm_at()
            self.assertIsNotNone(w.pending)
            self.assertEqual(w.pending[1], "--at clock time")

    def test_rearm_blocked_during_sock_job(self):
        # R4-1: while a socket send is in flight (pending consumed),
        # poll ticks must not re-arm --at into pending.
        import io
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w._at_fire = time.time() + 3600
            w._sock_job = {"thread": object()}
            w._rearm_at()
            self.assertIsNone(w.pending)
            w._sock_job = None
            w._rearm_at()
            self.assertIsNotNone(w.pending)
            self.assertEqual(w.pending[1], "--at clock time")

    def test_kitty_releases_do_not_promote_pending(self):
        # R4-3: kitty press/release pairs and arrow chunks must not
        # accumulate approvals into a draft.
        import io
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            clock = iter([100.0, 100.05, 100.1, 100.15, 100.2, 100.25])
            with mock.patch("time.monotonic",
                            side_effect=lambda: next(clock)):
                # plain-byte presses with CSI-u releases (kitty
                # terminals): releases must not erase the draft
                w._note_input(b"f")              # lone key: pending
                self.assertEqual(w._draft, 0)
                w._note_input(b"\x1b[102;1:3u")  # release f: preserve
                w._note_input(b"i")              # burst: counts both
                self.assertEqual(w._draft, 2)
                w._note_input(b"\x1b[105;1:3u")  # release i
                w._note_input(b"x")              # continuation
                self.assertEqual(w._draft, 3)
                w._note_input(b"\x1b[A")          # arrow: no text effect
                self.assertEqual(w._draft, 3)
            # approvals as CSI-u press/release pairs stay uncounted
            clock = iter([10.0, 10.05, 10.1, 10.15])
            with mock.patch("time.monotonic",
                            side_effect=lambda: next(clock)):
                w._note_input(b"\x1b[121;1u")
                w._note_input(b"\x1b[121;1:3u")
                w._note_input(b"\x1b[49;1u")
                w._note_input(b"\x1b[49;1:3u")
                self.assertEqual(w._draft, 3)  # unchanged (already 3)

    def test_noreset_replaces_distant_at(self):
        # R3-6: a NORESET stop now (fire in minutes) replaces a
        # distant --at pending instead of waiting behind it (and its
        # seen key being swallowed).
        import io
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            w.cwd = td
            at_fire = time.time() + 21600
            w._at_fire = at_fire
            self.assertTrue(w.schedule(at_fire, "--at clock time"))
            with mock.patch.object(
                    ca, "find_codex_reset",
                    return_value=f"{ca.USAGE_NORESET}:424242"):
                w.poll_sessions()
            self.assertIsNotNone(w.pending)
            self.assertEqual(w.pending[1], "codex session file")

    def test_kitty_alternate_key_releases_preserve_draft(self):
        # R6-3: Codex enables alternate-key reporting; Shift+H
        # releases as CSI 104:72;2:3u. Plain-byte typing must count.
        import io
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            clock = iter(200.0 + 0.05 * i for i in range(10))
            with mock.patch("time.monotonic",
                            side_effect=lambda: next(clock)):
                for ch, rel in [(b"H", b"\x1b[104:72;2:3u"),
                                (b"E", b"\x1b[101:69;2:3u"),
                                (b"L", b"\x1b[108:76;2:3u"),
                                (b"L", b"\x1b[108:76;2:3u"),
                                (b"O", b"\x1b[111:79;2:3u")]:
                    w._note_input(ch)
                    w._note_input(rel)
                self.assertEqual(w._draft, 5)

    def test_draft_ignores_arrows_and_ctrl_keys(self):
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w._note_input(b"\x1b[A\x1b[5~\x1b[Z")  # Up, PgUp, Shift+Tab
            self.assertEqual(w._draft, 0)
            w._note_input("á".encode())
            self.assertEqual(w._draft, 1)  # one CHARACTER, not 2 bytes
            w._note_input(b"\x7f")
            self.assertEqual(w._draft, 0)
            w._note_input(b"abc\x15")  # Ctrl-U clears line
            self.assertEqual(w._draft, 0)
            w._note_input(b"hi\x1b\r")  # Alt+Enter: not a submit
            self.assertEqual(w._draft, 2)
            w._note_input(b"bye\n")  # LF alone does not submit
            self.assertEqual(w._draft, 5)

    def test_noreset_guess_and_output_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            now = time.time()
            self.assertTrue(w.schedule(now + 600, "output 'try again at'",
                                       episode=now))
            # NORESET session guess must not replace output time
            self.assertFalse(w.schedule(now + 60, "codex session file",
                                        force=True, resets=None))
            self.assertTrue(w.pending[1].startswith("output"))
            w2 = self._bare_wrapper(td)
            w2.app_kind = "codex"
            self.assertTrue(w2.schedule(now + 60, "codex session file",
                                        force=True, resets=None))
            # output time replaces the guess
            self.assertTrue(w2.schedule(now + 3600, "output 'try again at'",
                                        episode=now))
            self.assertTrue(w2.pending[1].startswith("output"))

    def test_still_capped_noreset_requires_session_stop(self):
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            w.cwd = td
            with mock.patch.object(ca, "find_codex_reset",
                                    return_value=None):
                self.assertFalse(
                    w._still_capped("codex session file", None))
            with mock.patch.object(ca, "find_codex_reset",
                                    return_value=ca.USAGE_NORESET):
                self.assertTrue(
                    w._still_capped("codex session file", None))

    def test_claude_transcript_cd_still_matches_launch_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            proj = os.path.join(td, "projects", "p")
            os.makedirs(proj)
            path = os.path.join(proj, "a.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps({"type": "assistant", "cwd": td,
                                    "message": {"content": "hi"}}) + "\n")
                f.write(json.dumps({"type": "assistant",
                                    "cwd": os.path.join(td, "sub"),
                                    "isApiErrorMessage": True,
                                    "message": {"content": "limit"}}) + "\n")
            self.assertTrue(ca._claude_still_limited(
                td, projects=os.path.join(td, "projects")))

    def test_noreset_lockout_blocks_second_stop(self):
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            w.cwd = td
            w._last_noreset_send = time.time()
            with mock.patch.object(
                    ca, "find_codex_reset",
                    return_value=f"{ca.USAGE_NORESET}:99999"):
                w.poll_sessions()
                self.assertIsNone(w.pending)  # new stop mtime, still locked
            w._last_noreset_send = 0.0
            with mock.patch.object(
                    ca, "find_codex_reset",
                    return_value=f"{ca.USAGE_NORESET}:99999"):
                w.poll_sessions()
                self.assertIsNotNone(w.pending)

    def test_cancel_output_fire_no_noreset_rearm(self):
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            w.cwd = td
            now = time.time()
            self.assertTrue(w.schedule(now + 14400, "output 'try again at'",
                                       episode=now))
            sentinel = f"{ca.USAGE_NORESET}:777"
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=sentinel):
                w.poll_sessions()  # guess refused; key stays seen
                self.assertTrue(w.pending[1].startswith("output"))
                w.cancel("user input", user=True)
                w.poll_sessions()  # must NOT re-arm the guess
            self.assertIsNone(w.pending)

    def test_claude_any_matching_transcript_limited(self):
        with tempfile.TemporaryDirectory() as td:
            proj = os.path.join(td, "projects", "p")
            os.makedirs(proj)
            older = os.path.join(proj, "older.jsonl")
            newer = os.path.join(proj, "newer.jsonl")
            with open(older, "w") as f:
                f.write(json.dumps(
                    {"type": "assistant", "cwd": td,
                     "isApiErrorMessage": True,
                     "message": {"content": "session limit"}}) + "\n")
            with open(newer, "w") as f:
                f.write(json.dumps(
                    {"type": "assistant", "cwd": td,
                     "message": {"content": "resumed fine"}}) + "\n")
            old = time.time() - 100
            os.utime(older, (old, old))  # peer resumed first (newest file)
            self.assertTrue(ca._claude_still_limited(
                td, projects=os.path.join(td, "projects")))

    def test_draft_paste_and_kitty(self):
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w._note_input(b"\x1b[200~hello\rworld\x1b[201~")
            self.assertEqual(w._draft, 11)  # paste CR is literal text
            w._note_input(b"\x1b[97;1:3u")  # kitty key-release: no-op
            self.assertEqual(w._draft, 11)
            w._note_input(b"\x1b[99;5u")  # kitty Ctrl-C clears
            self.assertEqual(w._draft, 0)
            w._note_input(b"abc\x1b[99;5u")  # in-order: text then clear
            self.assertEqual(w._draft, 0)
            w._note_input(b"ab\x1b[13;1:3u")  # Enter RELEASE must not clear
            self.assertEqual(w._draft, 2)
            w._note_input(b"\x1b[117;5u")  # kitty Ctrl-U (cp 117) clears
            self.assertEqual(w._draft, 0)
            w._note_input(b"xy\x1b[99;133u")  # Ctrl-C+NumLock clears
            self.assertEqual(w._draft, 0)

    def test_limited_future_reset_keeps_episode_key(self):
        import io
        import threading
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.log_f = io.StringIO()
            w.app_kind = "codex"
            now = time.time()
            resets_r = int(now) + 3600
            future_ra = int(now) + 7200
            t = threading.Thread(target=lambda: None)
            t.start()
            t.join()
            w._sock_job = {
                "thread": t,
                "box": {"v": ("limited", {"rateLimits": {"primary": {
                    "resetsAt": future_ra}}})},
                "src": "codex session file", "resets": resets_r,
                "ep": resets_r, "episode": resets_r,
                "first_attempt": now, "cancelled": False}
            self.assertTrue(w._finish_sock_job())
            self.assertIsNotNone(w.pending)
            self.assertEqual(w.pending[2], resets_r)  # episode key intact
            self.assertGreater(w.pending[0], future_ra)

    def test_cancelled_episode_no_output_rearm(self):
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            w = self._bare_wrapper(td)
            w.app_kind = "codex"
            w.cwd = td
            resets_r = int(time.time()) + 3600
            when = datetime.datetime.fromtimestamp(
                resets_r).strftime("%-I:%M %p")
            notice = f"usage limit try again at {when}."
            with mock.patch.object(ca, "find_codex_reset",
                                   return_value=resets_r):
                w.poll_sessions()
                self.assertIsNotNone(w.pending)  # poll armed exact R
                w.scan_output(notice)  # refused: exact source pending
                self.assertEqual(w.pending[2], resets_r)
                w.cancel("user input", user=True)  # records R as cancelled
                self.assertIsNone(w.pending)
                w.scan_output(notice)  # redraw must NOT re-arm
            self.assertIsNone(w.pending)

    def test_cwd_captured_survives_deletion(self):
        import types
        with tempfile.TemporaryDirectory() as td:
            work = os.path.join(td, "work")
            os.makedirs(work)
            args = types.SimpleNamespace(
                min_delay_seconds=180, max_delay_seconds=600,
                no_notify=True, no_session_file=False,
                sessions_dir=td,
                control_file=os.path.join(td, "enabled"),
                no_control_file=False, message=None)
            cwd = os.getcwd()
            os.chdir(work)
            try:
                w = ca.Wrapper(args)
            finally:
                os.chdir(cwd)
            self.assertEqual(w.cwd, work)
            os.rmdir(work)  # wrapper must keep working with captured cwd
            self.assertEqual(w.cwd, work)


FAKE_AGENT = r"""
import sys
print("fake agent ready", flush=True)
for line in sys.stdin:
    print("GOT:" + line.rstrip("\r\n"), flush=True)
"""


def spawn_wrapper(td, resets_at, initial_enabled=True):
    sess = os.path.join(td, "sessions")
    make_rollout(os.path.join(sess, "2026", "12", "29"), td, resets_at)
    fake = os.path.join(td, "fake_agent.py")
    with open(fake, "w") as f:
        f.write(FAKE_AGENT)
    control = os.path.join(td, "state", "enabled")
    os.makedirs(os.path.dirname(control), exist_ok=True)
    with open(control, "w") as f:
        f.write("1\n" if initial_enabled else "0\n")
    master, slave = os.openpty()
    env = dict(os.environ, HOME=td,
               XDG_STATE_HOME=os.path.join(td, "xdg"))
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "continue-agent"),
         "--app", "codex",
         "--sessions-dir", sess, "--control-file", control,
         "--min-delay-seconds", "1", "--max-delay-seconds", "2",
         "--no-notify", "--", sys.executable, fake],
        stdin=slave, stdout=slave, stderr=slave, cwd=td, env=env,
        start_new_session=True)
    os.close(slave)
    return proc, master, control


def _reap(proc, master):
    """Kill the wrapper process group, reap it, close the pty master."""
    try:
        os.killpg(proc.pid, 9)
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    try:
        os.close(master)
    except OSError:
        pass


def read_until(master, needle, deadline):
    buf = b""
    while time.time() < deadline:
        r, _, _ = select.select([master], [], [], 0.2)
        if r:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            if needle in buf:
                return buf
    return buf


class IntegrationTests(unittest.TestCase):
    def test_at_sends_after_noreset_guess(self):
        # R8/R9: run()-level --at: an early NORESET guess send must
        # not suppress the --at fire seconds later (episode_precheck
        # with source=src), and --at sends when the session file
        # still shows the stop.
        with tempfile.TemporaryDirectory() as td:
            sess = os.path.join(td, "sessions", "2026", "12", "30")
            os.makedirs(sess)
            stop_ts = datetime.datetime.fromtimestamp(
                time.time(), datetime.timezone.utc).isoformat()
            lines = [
                {"type": "session_meta", "payload": {
                    "cwd": td, "thread_source": "user"}},
                {"type": "event_msg", "payload": {"rate_limits": {
                    "primary": {"used_percent": 100.0,
                                "window_minutes": 300},
                    "secondary": None}}},
                {"type": "event_msg", "payload": {
                    "type": "task_complete",
                    "error": {"codex_error_info":
                              "usage_limit_exceeded"}},
                 "timestamp": stop_ts},
            ]
            with open(os.path.join(
                    sess, "rollout-2026-12-30T00-00-00-x.jsonl"),
                    "w") as f:
                for ln in lines:
                    f.write(json.dumps(ln) + "\n")
            fake = os.path.join(td, "fake_agent.py")
            with open(fake, "w") as f:
                f.write(FAKE_AGENT)
            control = os.path.join(td, "state", "enabled")
            os.makedirs(os.path.dirname(control), exist_ok=True)
            with open(control, "w") as f:
                f.write("1\n")
            at_epoch = int(time.time()) + 8
            if at_epoch % 86400 < 15 or at_epoch % 86400 > 86385:
                self.skipTest("too close to midnight for --at clock")
            at_clock = time.strftime("%H:%M:%S", time.localtime(at_epoch))
            master, slave = os.openpty()
            env = dict(os.environ, HOME=td,
                       XDG_STATE_HOME=os.path.join(td, "xdg"))
            proc = subprocess.Popen(
                [sys.executable, os.path.join(ROOT, "continue-agent"),
                 "--app", "codex", "--at", at_clock,
                 "--sessions-dir", os.path.join(td, "sessions"),
                 "--control-file", control,
                 "--min-delay-seconds", "1", "--max-delay-seconds", "2",
                 "--no-notify", "--", sys.executable, fake],
                stdin=slave, stdout=slave, stderr=slave, cwd=td, env=env,
                start_new_session=True)
            os.close(slave)
            try:
                buf = b""
                deadline = time.time() + 30
                while time.time() < deadline \
                        and buf.count(b"GOT:continue") < 2:
                    r, _, _ = select.select([master], [], [], 0.2)
                    if r:
                        try:
                            chunk = os.read(master, 65536)
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf += chunk
                self.assertGreaterEqual(
                    buf.count(b"GOT:continue"), 2,
                    f"expected NORESET guess + --at sends, got {buf!r}")
            finally:
                _reap(proc, master)

    def test_at_user_cancel_sticks_near_fire(self):
        # R9-low: typing (or a lone Esc) shortly before a --at fire
        # must cancel it for good via the run() call sites
        # (cancel(user=True)); a no-input control still fires.
        for payload in (b"hello\r", b"\x1b", None):
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory() as td:
                    sess = os.path.join(td, "sessions")
                    os.makedirs(sess)
                    fake = os.path.join(td, "fake_agent.py")
                    with open(fake, "w") as f:
                        f.write(FAKE_AGENT)
                    at_epoch = int(time.time()) + 5
                    if at_epoch % 86400 < 15 \
                            or at_epoch % 86400 > 86385:
                        self.skipTest("too close to midnight for --at")
                    at_clock = time.strftime(
                        "%H:%M:%S", time.localtime(at_epoch))
                    master, slave = os.openpty()
                    env = dict(os.environ, HOME=td,
                               XDG_STATE_HOME=os.path.join(td, "xdg"))
                    proc = subprocess.Popen(
                        [sys.executable,
                         os.path.join(ROOT, "continue-agent"),
                         "--app", "codex", "--at", at_clock,
                         "--sessions-dir", sess, "--no-control-file",
                         "--min-delay-seconds", "1",
                         "--max-delay-seconds", "2", "--no-notify",
                         "--", sys.executable, fake],
                        stdin=slave, stdout=slave, stderr=slave, cwd=td,
                        env=env, start_new_session=True)
                    os.close(slave)
                    try:
                        if payload is not None:
                            time.sleep(1.5)
                            os.write(master, payload)
                        buf = b""
                        deadline = time.time() + 14
                        while time.time() < deadline:
                            r, _, _ = select.select(
                                [master], [], [], 0.2)
                            if r:
                                try:
                                    chunk = os.read(master, 65536)
                                except OSError:
                                    break
                                if not chunk:
                                    break
                                buf += chunk
                            if payload is None \
                                    and b"GOT:continue" in buf:
                                break
                        if payload is None:
                            self.assertIn(b"GOT:continue", buf)
                        else:
                            self.assertNotIn(b"GOT:continue", buf)
                    finally:
                        _reap(proc, master)

    def test_auto_continue_at_reset(self):
        with tempfile.TemporaryDirectory() as td:
            resets = int(time.time()) + 4
            proc, master, _ = spawn_wrapper(td, resets)
            try:
                out = read_until(master, b"GOT:continue",
                                 time.time() + 20)
                self.assertIn(b"GOT:continue", out)
                self.assertGreaterEqual(time.time(), resets - 1)
            finally:
                _reap(proc, master)

    def test_tray_disabled_blocks_then_enable_fires(self):
        with tempfile.TemporaryDirectory() as td:
            resets = int(time.time()) + 3
            proc, master, control = spawn_wrapper(
                td, resets, initial_enabled=False)
            try:
                out = read_until(master, b"GOT:continue", resets + 4)
                self.assertNotIn(b"GOT:continue", out)
                with open(control, "w") as f:
                    f.write("1\n")
                out = read_until(master, b"GOT:continue",
                                 time.time() + 10)
                self.assertIn(b"GOT:continue", out)
            finally:
                _reap(proc, master)

    def test_tray_window_disarm_blocks_then_arm_fires(self):
        with tempfile.TemporaryDirectory() as td:
            resets = int(time.time()) + 3
            proc, master, control = spawn_wrapper(td, resets, True)
            targets = os.path.join(os.path.dirname(control), "targets.json")
            try:
                with open(targets, "w") as f:
                    json.dump({str(proc.pid): False}, f)
                out = read_until(master, b"GOT:continue", resets + 4)
                self.assertNotIn(b"GOT:continue", out)
                with open(targets, "w") as f:
                    json.dump({str(proc.pid): True}, f)
                out = read_until(master, b"GOT:continue",
                                 time.time() + 10)
                self.assertIn(b"GOT:continue", out)
            finally:
                _reap(proc, master)

    def test_user_input_cancels(self):
        with tempfile.TemporaryDirectory() as td:
            resets = int(time.time()) + 5
            proc, master, _ = spawn_wrapper(td, resets)
            try:
                read_until(master, b"fake agent ready", time.time() + 5)
                time.sleep(1.5)  # let wrapper schedule the pending fire
                os.write(master, b"hello\r")
                out = read_until(master, b"GOT:hello", time.time() + 5)
                self.assertIn(b"GOT:hello", out)
                out2 = read_until(master, b"GOT:continue",
                                  resets + 4)
                self.assertNotIn(b"GOT:continue", out2)
            finally:
                _reap(proc, master)


if __name__ == "__main__":
    unittest.main(verbosity=2)
