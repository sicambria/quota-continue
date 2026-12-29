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
            cwd = os.getcwd()
            os.chdir(td)
            try:
                w.poll_sessions()
                self.assertIsNotNone(w.pending)
                self.assertTrue(w._still_capped("codex session file", resets))
                # session resumes: newest line now uncapped primary
                make_rollout(d, td, resets, used=3.0)
                self.assertFalse(w._still_capped("codex session file", resets))
            finally:
                os.chdir(cwd)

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
            older = make_rollout(d, td, 1700003600, used=100.0)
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
            self.assertEqual(ca.find_codex_reset(sess, td), 1700003600)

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
                os.killpg(proc.pid, 9)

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
                os.killpg(proc.pid, 9)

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
                os.killpg(proc.pid, 9)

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
                os.killpg(proc.pid, 9)


if __name__ == "__main__":
    unittest.main(verbosity=2)
