#!/usr/bin/env python3
"""Tests for continue-tray pure state logic (no display needed)."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
loader = importlib.machinery.SourceFileLoader(
    "continue_tray", os.path.join(ROOT, "continue-tray"))
spec = importlib.util.spec_from_loader("continue_tray", loader)
ct = importlib.util.module_from_spec(spec)
loader.exec_module(ct)


def write_instance(state_dir, pid, pending_fire, updated, cmd="codex"):
    d = os.path.join(state_dir, "instances")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{pid}.json"), "w") as f:
        json.dump({"pid": pid, "cmd": cmd, "enabled": True,
                   "pending_fire": pending_fire,
                   "pending_source": "codex session file",
                   "updated": updated}, f)


class TrayStateTests(unittest.TestCase):
    def test_parse_enabled(self):
        for s in ("1", "true", "Enabled\n", "YES"):
            self.assertTrue(ct.parse_enabled(s), s)
        for s in ("0", "false", "disabled", "", "garbage"):
            self.assertFalse(ct.parse_enabled(s), s)

    def test_missing_file_defaults_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(ct.read_enabled(td))

    def test_write_read_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            ct.write_enabled(td, False)
            self.assertFalse(ct.read_enabled(td))
            ct.write_enabled(td, True)
            self.assertTrue(ct.read_enabled(td))

    def test_load_state_filters_stale_and_dead(self):
        with tempfile.TemporaryDirectory() as td:
            now = time.time()
            write_instance(td, os.getpid(), now + 300, now)        # live, pending
            write_instance(td, 99999999, now + 600, now - 60)      # stale+dead
            write_instance(td, 99999998, now + 10, now)            # dead pid
            state = ct.load_state(td, now=now)
            self.assertEqual(state["count"], 1)
            # alive-but-stale (post-suspend wrapper) is kept, not dropped
            write_instance(td, os.getpid(), now + 300, now - 3600)
            state = ct.load_state(td, now=now)
            self.assertEqual(state["count"], 1)
            self.assertEqual(state["next_fire"], now + 300)
            self.assertTrue(state["enabled"])

    def test_load_state_picks_earliest_pending(self):
        with tempfile.TemporaryDirectory() as td:
            now = time.time()
            write_instance(td, os.getpid(), now + 900, now, cmd="late")
            state = ct.load_state(td, now=now)
            self.assertEqual(state["next_cmd"], "late")
            self.assertIn("next 'continue'", ct.status_line(state, now))

    def test_status_line_disabled(self):
        state = {"enabled": False, "count": 2, "next_fire": None}
        self.assertIn("Disabled", ct.status_line(state))

    def test_targets_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(ct.read_targets(td), {})
            ct.write_target(td, "1234", False)
            ct.write_target(td, "unwrapped:99", True)
            targets = ct.read_targets(td)
            self.assertEqual(targets, {"1234": False, "unwrapped:99": True})
            ct.write_target(td, "1234", True)
            self.assertTrue(ct.read_targets(td)["1234"])

    def test_detect_agents_and_exclude(self):
        with tempfile.TemporaryDirectory() as td:
            proc = os.path.join(td, "proc")
            pid = 424242
            d = os.path.join(proc, str(pid))
            os.makedirs(d)
            tty_nr = (136 << 8) | 6
            with open(os.path.join(d, "stat"), "w") as f:
                # pid comm state ppid pgrp session tty_nr ...
                f.write(f"{pid} (codex) S 1 {pid} {pid} {tty_nr} " + "0 " * 14 + "12345 0\n")
            with open(os.path.join(d, "cmdline"), "wb") as f:
                f.write(b"/home/u/bin/codex\0--yolo\0")
            os.symlink(td, os.path.join(d, "cwd"))
            # non-agent process must be ignored
            d2 = os.path.join(proc, "777")
            os.makedirs(d2)
            with open(os.path.join(d2, "stat"), "w") as f:
                f.write(f"777 (bash) S 1 777 777 777 {tty_nr} 0\n")
            agents = ct.detect_agents(proc)
            self.assertEqual(len(agents), 1)
            self.assertEqual(agents[0]["pid"], pid)
            self.assertEqual(agents[0]["tty"], "/dev/pts/6")
            self.assertEqual(agents[0]["cwd"], td)
            self.assertIn("--yolo", agents[0]["cmd"])
            self.assertEqual(ct.detect_agents(proc, exclude_pids={pid}), [])

    def test_tiocsti_graceful(self):
        # sysctl=1 is not sufficient on this kernel (EPERM without
        # ptrace-relation/CAP_SYS_ADMIN): contract is bool, never raises.
        master, slave = os.openpty()
        try:
            res = ct.tiocsti_inject(os.ttyname(slave), "continue\n")
            self.assertIsInstance(res, bool)
        finally:
            os.close(master)
            os.close(slave)

    def test_message_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(ct.read_message(td), "continue")  # default
            ct.write_message(td, "please continue the task")
            self.assertEqual(ct.read_message(td), "please continue the task")
            self.assertEqual(ct.load_state(td)["message"],
                             "please continue the task")
            with self.assertRaises(ValueError):
                ct.write_message(td, "   ")

    def test_status_line_uses_configured_message(self):
        state = {"enabled": True, "count": 1, "message": "resume!",
                 "next_fire": time.time() + 600}
        self.assertIn("next 'resume!'", ct.status_line(state))

    def test_send_test_unknown_pid_fails(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ct.send_test(td, 99999999)
            self.assertEqual(rc, 1)
            self.assertIsNone(json.loads(buf.getvalue())["method"])

    def test_key_events_mapping(self):
        ev = ct.key_events("continue\n")
        codes = [c for c, v in ev if v == 1]
        self.assertEqual(codes, [46, 24, 49, 20, 23, 49, 22, 18, 28])
        ev = ct.key_events("Go!")
        codes = [c for c, v in ev if v == 1]
        # G = shift+34, o = 24, ! = shift+2
        self.assertEqual(codes, [42, 34, 24, 42, 2])
        self.assertEqual(ct.key_events("€"), [])  # unmapped char skipped

    def test_uinput_type_mocked_modern_sequence(self):
        # Mocked: real call would type into the focused window (S1).
        import unittest.mock as mock
        calls = []

        def fake_ioctl(fd, req, arg=0):
            calls.append((req, arg))
            return 0

        with mock.patch("os.open", return_value=999), \
                mock.patch("fcntl.ioctl", fake_ioctl), \
                mock.patch("os.write", return_value=24), \
                mock.patch("time.sleep", lambda *_: None):
            self.assertTrue(ct.uinput_type("x"))
        reqs = [c[0] for c in calls]
        self.assertIn(0x405C5503, reqs)          # UI_DEV_SETUP correct nr
        self.assertIn(0x5501, reqs)              # UI_DEV_CREATE
        evbit = [a for r, a in calls if r == 0x40045564]
        self.assertEqual(evbit, [1])             # plain int arg (EV_KEY)
        keybits = [a for r, a in calls if r == 0x40045565]
        self.assertIn(28, keybits)               # Enter registered (H5)
        self.assertTrue(all(isinstance(a, int)
                            for r, a in calls if r != 0x405C5503))

    def test_classify_app(self):
        c = ct.classify_app
        self.assertEqual(c("codex", "/x/bin/codex --yolo", True), "codex")
        self.assertEqual(c("claude", "claude", True), "claude")
        self.assertEqual(c("opencode", "opencode", True), "opencode-cli")
        self.assertEqual(c("opencode", "/opt/opencode/opencode", False),
                         "opencode-desktop")
        self.assertIsNone(c("opencode", "opencode serve --service", False))
        self.assertIsNone(c("opencode-pty", "opencode-pty daemon", False))
        self.assertIsNone(c("opencode", "opencode --type=renderer", False))
        self.assertIsNone(c("claude-desktop", "claude-desktop --type=zygote", False))
        self.assertIsNone(c("bash", "bash", True))
        # GUI apps
        self.assertEqual(c("claude-desktop",
                           "/usr/lib/claude-desktop/claude-desktop", False),
                         "claude-desktop")
        self.assertEqual(c("codex", "/opt/codex-app/codex", False),
                         "codex-desktop")
        self.assertEqual(c("codex", "/opt/codex/resources/app.asar", False),
                         "codex-desktop")
        self.assertIsNone(c("codex", "/x/bin/codex app-server --listen unix://", False))
        self.assertIsNone(c("codex-code-mode", "/x/bin/codex-code-mode-host", False))
        self.assertEqual(c("codex", "/x/bin/codex --yolo", True), "codex")

    def test_apps_config_roundtrip_and_priority(self):
        with tempfile.TemporaryDirectory() as td:
            summ = ct.apps_summary(ct.read_config(td))
            self.assertEqual(sorted(summ), sorted(ct.APPS))
            self.assertTrue(all(s["enabled"] for s in summ.values()))
            ct.write_message(td, "global msg")
            ct.set_app_field(td, "claude", enabled=False, message="go claude",
                             min_delay_seconds=60, max_delay_seconds=120)
            ct.set_app_field(td, "codex", enabled=False)
            cfg = ct.read_config(td)
            self.assertEqual(cfg["message"], "global msg")  # preserved
            self.assertFalse(ct.apps_summary(cfg)["claude"]["enabled"])
            self.assertEqual(ct.read_message(td, "claude"), "go claude")
            self.assertEqual(ct.read_message(td, "codex"), "global msg")
            self.assertEqual(ct.app_delays(cfg, "claude", 180, 600), [60, 120])
            self.assertEqual(ct.app_delays(cfg, "codex", 180, 600), [180, 600])
            ct.set_app_field(td, "claude", message=None)  # clears override
            self.assertEqual(ct.read_message(td, "claude"), "global msg")
            state = ct.load_state(td)
            self.assertNotIn("off:", ct.status_line(state))  # off not shown
            # all apps remain in state (menu lists all, incl. disabled,
            # so they can be re-activated from the tray)
            self.assertEqual(set(state["apps"]), set(ct.APPS))
            self.assertFalse(state["apps"]["claude"]["enabled"])

    def test_detect_opencode_cli_and_desktop(self):
        with tempfile.TemporaryDirectory() as td:
            proc = os.path.join(td, "proc")

            def fake(pid, comm, tty_nr, cmdline):
                d = os.path.join(proc, str(pid))
                os.makedirs(d)
                with open(os.path.join(d, "stat"), "w") as f:
                    f.write(f"{pid} ({comm}) S 1 {pid} {pid} {tty_nr} " + "0 " * 14 + "12345 0\n")
                with open(os.path.join(d, "cmdline"), "wb") as f:
                    f.write(cmdline)
                os.symlink(td, os.path.join(d, "cwd"))

            fake(111, "opencode", (136 << 8) | 1, b"opencode\0")
            fake(222, "opencode", 0, b"/opt/OpenCode/opencode\0")
            fake(333, "opencode", 0, b"opencode\0serve\0--service\0")
            fake(444, "opencode", 0, b"opencode\0--type=renderer\0")
            agents = {a["pid"]: a for a in ct.detect_agents(proc)}
            self.assertEqual(agents[111]["app"], "opencode-cli")
            self.assertEqual(agents[111]["tty"], "/dev/pts/1")
            self.assertEqual(agents[222]["app"], "opencode-desktop")
            self.assertNotIn(333, agents)
            self.assertNotIn(444, agents)

    def test_script_signature_detects_change(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "continue-tray")
            with open(p, "w") as f:
                f.write("v1")
            sig1 = ct.script_signature([p])
            time.sleep(0.02)
            with open(p, "a") as f:
                f.write("v2-longer")
            self.assertNotEqual(sig1, ct.script_signature([p]))
            self.assertEqual(ct.script_signature([p + ".missing"]),
                             ((p + ".missing", 0, 0),))

    def test_tray_state_and_send_channel_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            ct.save_tray_state(td, {424242: {1700003600}})
            self.assertEqual(ct.load_tray_state(td),
                             {"seen_resets": {"424242": [1700003600]},
                              "schedules": [], "noreset_cwd": {}})
            nonce = ct.write_send_request(td, 424242)
            req = ct.load_send_request(td)
            self.assertEqual(req["pid"], 424242)
            self.assertEqual(req["nonce"], nonce)
            ct.write_send_result(td, {"nonce": nonce, "method": "tiocsti"})
            self.assertEqual(ct.read_send_result(td)["nonce"], nonce)
            # unknown pid: execute refuses before any delivery attempt
            res = ct.execute_send_test(td, 99999999)
            self.assertIsNone(res["method"])
            self.assertIn("no agent window", res["error"])

    def test_auto_arm_identity_persists(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(ct.identity_armed(td, "codex", "/work"))
            ct.set_auto_arm(td, "codex", "/work", True)
            self.assertTrue(ct.identity_armed(td, "codex", "/work"))
            self.assertFalse(ct.identity_armed(td, "codex", "/other"))
            self.assertFalse(ct.identity_armed(td, "claude", "/work"))
            ct.set_auto_arm(td, "codex", "/work", False)
            self.assertFalse(ct.identity_armed(td, "codex", "/work"))

    def test_relaunch_command_shape(self):
        cmd = ct.relaunch_command(
            {"argv": ["codex", "--yolo"], "cwd": "/work"})
        self.assertIsNotNone(cmd)
        self.assertIn("--", cmd)
        self.assertIn("/work", " ".join(cmd))
        self.assertTrue(cmd[-3:] == ["--", "codex", "--yolo"]
                        or cmd[-1] == "--yolo")
        self.assertIsNone(ct.relaunch_command({"argv": [], "cwd": "/x"}))

    def test_combined_next_and_visible_windows(self):
        state = {
            "enabled": True, "focused_typing": False, "message": "continue",
            "apps": {a: {"enabled": a != "claude"} for a in ct.APPS},
            "instances": [
                {"pid": 1, "starttime": "10", "app": "codex",
                 "enabled": True, "pending_fire": 5000, "message": "go"},
                {"pid": 2, "starttime": "20", "app": "claude",
                 "enabled": False, "pending_fire": 4000,
                 "message": "claude-msg"},
                {"pid": 9, "starttime": "90", "app": "codex",
                 "enabled": False, "pending_fire": None, "message": "go"},
            ],
            "targets": {"2:20": True, "9:90": False},
        }
        scheds = [{"fire": 4500, "agent": {"app": "codex"}},
                  {"fire": 3000, "agent": {"app": "claude"}}]
        fire, msg = ct.combined_next(state, scheds)
        self.assertEqual(fire, 4500)   # claude entries excluded (app off)
        self.assertIsNone(msg)
        agents = [
            {"pid": 3, "starttime": "30", "app": "codex", "cwd": "/w"},
            {"pid": 4, "starttime": "40", "app": "opencode-cli",
             "cwd": "/w"},
            {"pid": 5, "starttime": "50", "app": "claude", "cwd": "/w"},
            {"pid": 6, "starttime": "60", "app": "codex-desktop",
             "cwd": "/w"},
            {"pid": 7, "starttime": "70", "app": "claude-desktop",
             "cwd": "/w"},
        ]
        with tempfile.TemporaryDirectory() as td:
            wrapped, unwrapped = ct.filter_visible_windows(
                state, agents, td)
        # claude inst hidden (app off); disarmed codex inst still listed (M9)
        self.assertEqual([i["pid"] for i in wrapped], [1, 9])
        # codex + codex-desktop schedulable shown; opencode unarmed hidden;
        # claude GUI here is app-off in this fixture's apps map -> hidden
        self.assertEqual([a["pid"] for a in unwrapped], [3, 6])

    def test_about_constants_public_repo(self):
        self.assertEqual(ct.REPO_URL,
                         "https://github.com/sicambria/quota-continue")
        self.assertRegex(ct.VERSION, r"^\d+\.\d+\.\d+$")


    def test_descendants_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            proc = os.path.join(td, "proc")
            def kid(pid, children):
                d = os.path.join(proc, str(pid), "task", str(pid))
                os.makedirs(d)
                with open(os.path.join(d, "children"), "w") as f:
                    f.write(" ".join(str(c) for c in children))
            kid(100, [200]); kid(200, [300]); kid(300, [])
            self.assertEqual(ct._descendants({100}, proc), {200, 300})

    def test_load_send_request_validation(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "send-request.json")
            with open(p, "w") as f:
                json.dump({"pid": "nope", "nonce": "x"}, f)
            self.assertIsNone(ct.load_send_request(td))
            with open(p, "w") as f:
                json.dump({"pid": 4242, "nonce": "y", "ts": 1.0}, f)
            self.assertEqual(ct.load_send_request(td)["pid"], 4242)


    def test_load_state_malformed_instance_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            d = os.path.join(td, "instances")
            os.makedirs(d)
            with open(os.path.join(d, "bad.json"), "w") as f:
                f.write("{not json")
            with open(os.path.join(d, "list.json"), "w") as f:
                json.dump([1, 2], f)
            with open(os.path.join(d, "badts.json"), "w") as f:
                json.dump({"pid": os.getpid(), "updated": "x"}, f)
            state = ct.load_state(td)  # must not raise
            self.assertEqual(state["count"], 0)

    def test_focused_text_ok_layouts(self):
        import unittest.mock as mock
        orig = ct._focused_text_ok
        with mock.patch.object(ct, "_layouts", return_value=["us"]):
            self.assertIsNone(orig("keep going!"))
        with mock.patch.object(ct, "_layouts", return_value=["hu"]):
            self.assertIsNone(orig("continue"))
            self.assertIsNotNone(orig("keep going!"))
            self.assertIsNotNone(orig("yoga"))
        with mock.patch.object(ct, "_layouts", return_value=["fr"]):
            self.assertIsNotNone(orig("warm"))

    def test_execute_send_test_focused_gate(self):
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "claude-desktop", "tty": "",
                 "comm": "claude-desktop", "cwd": "/w"}
        with tempfile.TemporaryDirectory() as td:
            def run_case(focused, cfg=None):
                if cfg is not None:
                    with open(os.path.join(td, "config.json"), "w") as f:
                        json.dump(cfg, f)
                elif os.path.exists(os.path.join(td, "config.json")):
                    os.unlink(os.path.join(td, "config.json"))
                with mock.patch.object(ct, "unwrapped_agents",
                                       return_value=[agent]), \
                        mock.patch.object(ct, "deliver_exact",
                                          autospec=True,
                                          return_value=None), \
                        mock.patch.object(ct, "_window_focused",
                                          return_value=focused), \
                        mock.patch.object(ct, "deliver_focused",
                                          return_value="uinput-focused") as df:
                    res = ct.execute_send_test(td, 4242, focused_ok=True)
                return res, df

            res, df = run_case(True)   # auto (default): focused -> types
            self.assertEqual(res["method"], "uinput-focused")
            df.assert_called_once()
            res, df = run_case(False)  # not focused -> never types
            self.assertIsNone(res["method"])
            self.assertIn("not focused", res.get("focused_skipped", ""))
            df.assert_not_called()
            res, df = run_case(True, cfg={"focused_typing": False})
            self.assertIsNone(res["method"])  # kill switch wins
            df.assert_not_called()

    def test_deliver_exact_retry_never_types(self):
        import types
        import unittest.mock as mock
        stub = types.SimpleNamespace(
            codex_socket_deliver_default=lambda *a, **k: ("retry", "x"))
        with mock.patch.object(ct, "_ca", return_value=stub), \
                mock.patch.object(ct, "tiocsti_inject",
                                  return_value=True) as ti:
            # autospec-shaped: deliver_exact itself enforces the contract
            self.assertEqual(
                ct.deliver_exact("/dev/pts/9", "continue", app="codex",
                                 cwd="/w"),
                "retry")
            ti.assert_not_called()

    def test_layouts_parse_full_tuples_and_variants(self):
        import unittest.mock as mock

        class _Out:
            stdout = "[('xkb', 'us+dvorak'), ('ibus', 'm17n')]"
            returncode = 0

        ct._LAYOUT_CACHE[0] = None
        with mock.patch.object(ct.subprocess, "run", return_value=_Out()):
            self.assertEqual(ct._layouts(), ["us+dvorak", "__unknown__"])
        ct._LAYOUT_CACHE[0] = None
        with mock.patch.object(ct, "_layouts", return_value=[]):
            self.assertIsNotNone(ct._focused_text_ok("continue"))
        with mock.patch.object(ct, "_layouts", return_value=["us+dvorak"]):
            self.assertIsNotNone(ct._focused_text_ok("continue"))
        with mock.patch.object(ct, "_layouts", return_value=["ru"]):
            self.assertIsNotNone(ct._focused_text_ok("continue"))
        with mock.patch.object(ct, "_layouts",
                               return_value=["de+nodeadkeys"]):
            self.assertIsNone(ct._focused_text_ok("continue"))

    def test_corrupt_config_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "config.json")
            ct._CONFIG_CACHE.pop(path, None)
            with open(path, "w") as f:
                f.write("{broken")
            cfg = ct.read_config(td)
            self.assertFalse(ct.apps_summary(cfg)["codex"]["enabled"])
            self.assertFalse(ct.read_focused_typing(td))
            # last-good wins once a good parse has been seen
            with open(path, "w") as f:
                json.dump({"apps": {"codex": {"enabled": True}}}, f)
            ct.read_config(td)
            with open(path, "w") as f:
                f.write("{broken again")
            self.assertTrue(
                ct.apps_summary(ct.read_config(td))["codex"]["enabled"])

    def test_explicit_disarm_overrides_identity(self):
        targets = {"unwrapped:5:99": False}
        self.assertIs(
            ct.explicit_target_armed(targets, "unwrapped:5:99",
                                     "unwrapped:5"),
            False)
        self.assertIsNone(
            ct.explicit_target_armed({}, "unwrapped:5:99", "unwrapped:5"))

    def test_tray_running_uses_flock_not_pid(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "tray.pid"), "w") as f:
                f.write(str(os.getpid()))  # alive pid, but no flock held
            self.assertFalse(ct._tray_running(td))

    def test_relaunch_replays_wrapper_flags(self):
        import unittest.mock as mock
        launch = {"argv": ["codex", "--yolo"], "cwd": "/w",
                  "wrapper_argv": ["--app", "codex", "--message", "go"]}
        with mock.patch.object(ct.shutil, "which", return_value="/bin/ptyxis"):
            cmd = ct.relaunch_command(launch)
        self.assertIsNotNone(cmd)
        _ca_idx = next(i for i, c in enumerate(cmd)
                       if c.endswith("continue-agent"))
        self.assertLess(cmd.index("--message"),
                        cmd.index("--", _ca_idx))
        self.assertIn("go", cmd)

    def _fire_ctx(self, td, schedules, ca_stub):
        import types
        return types.SimpleNamespace(
            ca=ca_stub, schedules=schedules, seen_resets={}, awaiting={},
            state_dir=td, sessions_dir=td)

    def test_fire_due_delivers_exact_without_bad_kwarg(self):
        # C1 regression: fire path called deliver_exact(allow_focused=…)
        # which raised TypeError and left the schedule looping forever.
        # autospec makes any signature drift fail loudly here.
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "claude", "tty": "/dev/pts/9",
                 "comm": "claude", "cwd": "/w", "starttime": "99"}
        with tempfile.TemporaryDirectory() as td:
            schedules = {4242: {"fire": 100.0, "agent": agent,
                                "resets": None}}
            ctx = self._fire_ctx(td, schedules, None)
            state = {"enabled": True, "apps": {}, "focused_typing": False,
                     "targets": {"unwrapped:4242:99": True}}
            with mock.patch.object(ct, "unwrapped_agents",
                                   return_value=[agent]), \
                    mock.patch.object(ct, "notify", lambda *a: None), \
                    mock.patch.object(ct, "deliver_exact", autospec=True,
                                      return_value="tiocsti") as de:
                ct._fire_due(ctx, state, 200.0)
            de.assert_called_once()
            self.assertNotIn("allow_focused", de.call_args.kwargs)
            self.assertNotIn(4242, schedules)  # consumed, not looping

    def test_fire_due_stale_target_never_delivers(self):
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "claude", "tty": "/dev/pts/9",
                 "comm": "claude", "cwd": "/w", "starttime": "99"}
        with tempfile.TemporaryDirectory() as td:
            schedules = {4242: {"fire": 100.0, "agent": agent,
                                "resets": None}}
            ctx = self._fire_ctx(td, schedules, None)
            state = {"enabled": True, "apps": {}, "focused_typing": False,
                     "targets": {"unwrapped:4242:99": True}}
            with mock.patch.object(ct, "unwrapped_agents",
                                   return_value=[]), \
                    mock.patch.object(ct, "deliver_exact",
                                      autospec=True) as de:
                ct._fire_due(ctx, state, 200.0)
            de.assert_not_called()
            self.assertNotIn(4242, schedules)

    def test_fire_due_socket_retry_reschedules_without_typing(self):
        import types
        import time
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "codex", "tty": "/dev/pts/9",
                 "comm": "codex", "cwd": "/w", "starttime": "99"}
        resets = 1700003600
        stub = types.SimpleNamespace(
            find_codex_reset=lambda *a, **k: resets,
            codex_socket_deliver_default=lambda *a, **k: ("retry", "boom"))
        with tempfile.TemporaryDirectory() as td:
            schedules = {4242: {"fire": 100.0, "agent": agent,
                                "resets": resets}}
            ctx = self._fire_ctx(td, schedules, stub)
            state = {"enabled": True, "apps": {}, "focused_typing": False,
                     "targets": {"unwrapped:4242:99": True}}
            with mock.patch.object(ct, "unwrapped_agents",
                                   return_value=[agent]), \
                    mock.patch.object(ct, "deliver_exact",
                                      autospec=True) as de:
                ct._fire_due(ctx, state, float(resets))
                for _ in range(50):
                    if 4242 in schedules and \
                            schedules[4242]["fire"] > resets + 10:
                        break
                    time.sleep(0.05)
                    ct._fire_due(ctx, state, float(resets + 1))
            de.assert_not_called()  # retry must never fall through to typing
            self.assertIn(4242, schedules)
            self.assertGreater(schedules[4242]["fire"], resets + 10)

    def test_poll_noreset_episode_dedupes(self):
        # H-1: a NORESET stop must be attempted exactly once per episode,
        # not re-scheduled every poll while the session reads stopped.
        import types
        import unittest.mock as mock
        sentinel = "__usage_noreset__:12345"
        agent = {"pid": 4242, "app": "codex", "tty": "/dev/pts/9",
                 "comm": "codex", "cwd": "/w", "starttime": "99"}
        stub = types.SimpleNamespace(
            USAGE_NORESET="__usage_noreset__",
            find_stopped_threads=lambda *a, **k: [("t1", "/r", sentinel)])
        with tempfile.TemporaryDirectory() as td:
            schedules, seen = {}, {}
            ctx = types.SimpleNamespace(
                ca=stub, schedules=schedules, seen_resets=seen,
                last_poll=[0.0], state_dir=td, sessions_dir=td,
                min_delay=180, max_delay=600, cwd_multi_warned={},
                gui_probe={"thread": None, "box": None})
            state = {"enabled": True, "apps": {},
                     "targets": {"unwrapped:4242:99": True},
                     "instances": []}
            with mock.patch.object(ct, "notify", lambda *a: None):
                ct._poll_unwrapped(ctx, state, [agent], 1000.0)
                self.assertIn(4242, schedules)
                self.assertEqual(schedules[4242]["resets"], sentinel)
                # attempt marked seen (as _fire_due does), schedule gone
                seen.setdefault("thread:t1", set()).add(sentinel)
                schedules.clear()
                ctx.last_poll[0] = 0.0
                ct._poll_unwrapped(ctx, state, [agent], 2000.0)
            self.assertNotIn(4242, schedules)

    def test_fire_due_noreset_sent_marks_seen(self):
        import types
        import time
        import unittest.mock as mock
        sentinel = "__usage_noreset__:12345"
        agent = {"pid": 4242, "app": "codex", "tty": "/dev/pts/9",
                 "comm": "codex", "cwd": "/w", "starttime": "99"}
        stub = types.SimpleNamespace(
            find_codex_reset=lambda *a, **k: sentinel,
            codex_socket_deliver_default=lambda *a, **k: ("sent", "tid1"))
        with tempfile.TemporaryDirectory() as td:
            schedules = {4242: {"fire": 100.0, "agent": agent,
                                "resets": sentinel}}
            ctx = self._fire_ctx(td, schedules, stub)
            state = {"enabled": True, "apps": {}, "focused_typing": False,
                     "targets": {"unwrapped:4242:99": True}}
            with mock.patch.object(ct, "unwrapped_agents",
                                   return_value=[agent]), \
                    mock.patch.object(ct, "notify", lambda *a: None), \
                    mock.patch.object(ct, "deliver_exact",
                                      autospec=True) as de:
                ct._fire_due(ctx, state, 200.0)
                for _ in range(50):
                    if 4242 not in schedules:
                        break
                    time.sleep(0.05)
                    ct._fire_due(ctx, state, 201.0)
            de.assert_not_called()
            _seen = ctx.seen_resets.get("4242:99", set())
            self.assertIn(sentinel, _seen)
            self.assertTrue(any(str(s).startswith("__noreset_lock__:")
                                for s in _seen))
            self.assertIn("__noreset_blocked__", _seen)  # M2 latch

    def test_poll_noreset_lockout_second_stop(self):
        import types
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "codex", "tty": "/dev/pts/9",
                 "comm": "codex", "cwd": "/w", "starttime": "99"}
        stub = types.SimpleNamespace(
            USAGE_NORESET="__usage_noreset__",
            find_stopped_threads=lambda *a, **k: [
                ("t1", "/r", "__usage_noreset__:99999")])
        with tempfile.TemporaryDirectory() as td:
            schedules = {}
            seen = {"thread:t1": {"__noreset_lock__:1900"}}
            ctx = types.SimpleNamespace(
                ca=stub, schedules=schedules, seen_resets=seen,
                last_poll=[0.0], state_dir=td, sessions_dir=td,
                min_delay=180, max_delay=600, cwd_multi_warned={},
                gui_probe={"thread": None, "box": None})
            state = {"enabled": True, "apps": {},
                     "targets": {"unwrapped:4242:99": True},
                     "instances": []}
            with mock.patch.object(ct, "notify", lambda *a: None):
                ct._poll_unwrapped(ctx, state, [agent], 2000.0)
            self.assertNotIn(4242, schedules)  # locked out despite new key

    def test_poll_noreset_blocked_until_resumed(self):
        # M2: latch aged past the 1h lockout still blocks a new stop
        # key until poll observes the session uncapped (None).
        import types
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "codex", "tty": "/dev/pts/9",
                 "comm": "codex", "cwd": "/w", "starttime": "99"}
        holder = {"v": "__usage_noreset__:99999"}
        stub = types.SimpleNamespace(
            USAGE_NORESET="__usage_noreset__",
            resumed_evidence_from_rollout_file=(
                lambda path: holder["v"] is None),
            find_stopped_threads=lambda *a, **k: [
                ("t1", "/r", holder["v"])] if holder["v"] else [])
        with tempfile.TemporaryDirectory() as td:
            schedules = {}
            seen = {"thread:t1": {"__noreset_blocked__",
                                  "__noreset_lock__:100"}}
            ctx = types.SimpleNamespace(
                ca=stub, schedules=schedules, seen_resets=seen,
                last_poll=[0.0], state_dir=td, sessions_dir=td,
                min_delay=180, max_delay=600, cwd_multi_warned={},
                gui_probe={"thread": None, "box": None},
                noreset_cwd={4242: {"cwd": "/w", "path": "/r",
                                    "skey": "thread:t1"}})
            state = {"enabled": True, "apps": {},
                     "targets": {"unwrapped:4242:99": True},
                     "instances": []}
            with mock.patch.object(ct, "notify", lambda *a: None):
                ct._poll_unwrapped(ctx, state, [agent], 100000.0)
                self.assertNotIn(4242, schedules)  # latch, not lockout
                holder["v"] = None
                ctx.last_poll[0] = 0.0
                ct._poll_unwrapped(ctx, state, [agent], 100010.0)
                self.assertNotIn("__noreset_blocked__",
                                 seen.get("thread:t1", set()))
                holder["v"] = "__usage_noreset__:99999"
                ctx.last_poll[0] = 0.0
                ct._poll_unwrapped(ctx, state, [agent], 100020.0)
            self.assertIn(4242, schedules)

    def test_gui_probe_prefers_rollout_reset(self):
        # M3: rollout resets_at wins over the account RPC reset (which
        # belongs to the next window when probed after the reset).
        import types

        class FakeClient:
            def call(self, method, params):
                return {"rateLimits": {"primary": {"resetsAt": 9999}}}

            def close(self):
                pass

        def mk_stub(rollout):
            return types.SimpleNamespace(
                CodexSocket=lambda: FakeClient(),
                _stopped_candidates=lambda call, cwd, **k: (
                    ["t1"], False, {"cwd": "/w",
                                    "path": "/rollout/x.jsonl"}),
                reset_from_rollout_file=lambda path: rollout,
                find_codex_reset=lambda sd, cwd: rollout)

        with tempfile.TemporaryDirectory() as td:
            box = {}
            ct._gui_probe_worker(mk_stub(1111), "/sess", td, 4242, "99",
                                 box)
            self.assertEqual(box["resets"], 1111)
            self.assertEqual(box["thread_id"], "t1")
            box = {}
            ct._gui_probe_worker(
                mk_stub("__usage_noreset__:5"), "/sess", td, 4242, "99",
                box)
            self.assertEqual(box["resets"], 9999)  # RPC fallback

    def test_normalize_global_delays_one_sided(self):
        # L1: tray CLI --min-delay-seconds 900 alone means 900-900.
        self.assertEqual(ct._normalize_global_delays(900, None),
                         (900, 900))
        self.assertEqual(ct._normalize_global_delays(None, 60), (60, 60))
        self.assertEqual(ct._normalize_global_delays(None, None),
                         (180, 600))
        self.assertEqual(ct._normalize_global_delays(600, 180),
                         (180, 600))

    def test_send_test_gui_thread_skips_focused(self):
        # S1: with a known GUI thread, focused typing is refused.
        import types
        import unittest.mock as mock

        class FakeClient:
            def call(self, method, params):
                return {}

            def close(self):
                pass

        stub = types.SimpleNamespace(
            CodexSocket=lambda: FakeClient(),
            _stopped_candidates=lambda call, cwd, **k: (
                ["t-gui"], False, {"cwd": "/w"}),
            find_codex_reset=lambda *a, **k: 1700003600)
        agent = {"pid": 4242, "app": "codex-desktop", "tty": "",
                 "comm": "codex-desktop", "cwd": "/w", "starttime": "99"}
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(ct, "unwrapped_agents",
                                   return_value=[agent]), \
                    mock.patch.object(ct, "_ca", return_value=stub), \
                    mock.patch.object(ct, "deliver_exact", autospec=True,
                                      return_value=None), \
                    mock.patch.object(ct, "_window_focused",
                                      return_value=True), \
                    mock.patch.object(ct, "deliver_focused",
                                      return_value="uinput-focused") as df:
                res = ct.execute_send_test(td, 4242, focused_ok=True)
            self.assertIsNone(res["method"])
            df.assert_not_called()
            self.assertIn("GUI thread", res.get("focused_skipped", ""))

    def test_fire_due_gui_thread_skips_focused(self):
        # S1: fire path must not fall back to focused typing when the
        # exact GUI thread is known and the socket said not_sent_safe.
        import types
        import time
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "codex-desktop", "tty": "",
                 "comm": "codex-desktop", "cwd": "/w", "starttime": "99"}
        stub = types.SimpleNamespace(
            find_codex_reset=lambda *a, **k: 1700003600,
            codex_socket_deliver_default=lambda *a, **k: (
                "not_sent_safe", "x"))
        with tempfile.TemporaryDirectory() as td:
            schedules = {4242: {"fire": 100.0, "agent": agent,
                                "resets": 1700003600,
                                "thread_id": "t-gui", "thread_cwd": "/w"}}
            ctx = self._fire_ctx(td, schedules, stub)
            state = {"enabled": True, "apps": {}, "focused_typing": True,
                     "targets": {"unwrapped:4242:99": True}}
            with mock.patch.object(ct, "unwrapped_agents",
                                   return_value=[agent]), \
                    mock.patch.object(ct, "notify", lambda *a: None), \
                    mock.patch.object(ct, "deliver_exact", autospec=True,
                                      return_value=None), \
                    mock.patch.object(ct, "_window_focused",
                                      return_value=True), \
                    mock.patch.object(ct, "deliver_focused",
                                      return_value="uinput-focused") as df:
                ct._fire_due(ctx, state, 200.0)
                for _ in range(50):
                    if 4242 not in schedules:
                        break
                    time.sleep(0.05)
                    ct._fire_due(ctx, state, 201.0)
            df.assert_not_called()

    def test_poll_gui_no_stopped_thread_clears_latch(self):
        # R3-3 (GUI): no stopped thread found is NOT enough (our own
        # failing turn is merely active): the latch clears only on
        # positive rollout evidence for the recorded thread cwd, and
        # never on a failed probe.
        import types
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "codex-desktop", "tty": "",
                 "comm": "codex-desktop", "cwd": "/w", "starttime": "99"}
        holder = {"resumed": False}
        stub = types.SimpleNamespace(
            USAGE_NORESET="__usage_noreset__",
            resumed_evidence_from_rollout_file=(
                lambda path: holder["resumed"]),
            find_codex_resumed=lambda *a, **k: False,
            find_codex_reset=lambda *a, **k: None)
        with tempfile.TemporaryDirectory() as td:
            seen = {"4242:99": {"__noreset_blocked__"}}
            box = {"pid": 4242, "starttime": "99", "thread_id": None,
                   "thread_cwd": None, "resets": None,
                   "probe_failed": False, "ambiguous": False}
            ctx = types.SimpleNamespace(
                ca=stub, schedules={}, seen_resets=seen,
                last_poll=[0.0], state_dir=td, sessions_dir=td,
                min_delay=180, max_delay=600, cwd_multi_warned={},
                gui_probe={"thread": None, "box": box},
                noreset_cwd={4242: {"cwd": "/w",
                                    "path": "/rollout/x.jsonl"}})
            state = {"enabled": True, "apps": {},
                     "targets": {"unwrapped:4242:99": True},
                     "instances": []}
            with mock.patch.object(ct, "notify", lambda *a: None):
                ct._poll_unwrapped(ctx, state, [agent], 1000.0)
            self.assertIn("__noreset_blocked__", seen["4242:99"])
            holder["resumed"] = True
            ctx.gui_probe["box"] = box  # poll consumed it last tick
            ctx.last_poll[0] = 0.0
            with mock.patch.object(ct, "notify", lambda *a: None):
                ct._poll_unwrapped(ctx, state, [agent], 2000.0)
            self.assertNotIn("__noreset_blocked__",
                             seen.get("4242:99", set()))
            seen["4242:99"].add("__noreset_blocked__")
            box["probe_failed"] = True
            ctx.gui_probe["box"] = box
            ctx.last_poll[0] = 0.0
            with mock.patch.object(ct, "notify", lambda *a: None):
                ct._poll_unwrapped(ctx, state, [agent], 3000.0)
            self.assertIn("__noreset_blocked__", seen["4242:99"])

    def test_fire_due_gui_reverify_uses_thread_path(self):
        # R3-4: fire-time reverify reads the thread's own rollout
        # file; a newer same-cwd session must not veto the send.
        import types
        import time
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "codex-desktop", "tty": "",
                 "comm": "codex-desktop", "cwd": "/w", "starttime": "99"}
        calls = []

        def _sock(*a, **k):
            calls.append(1)
            return ("sent", "t-gui")

        stub = types.SimpleNamespace(
            find_codex_reset=lambda *a, **k: 9999999998,
            reset_from_rollout_file=lambda path: 1700003600,
            codex_socket_deliver_default=_sock)
        with tempfile.TemporaryDirectory() as td:
            schedules = {4242: {"fire": 100.0, "agent": agent,
                                "resets": 1700003600,
                                "thread_id": "t-gui", "thread_cwd": "/w",
                                "thread_path": "/rollout/x.jsonl"}}
            ctx = self._fire_ctx(td, schedules, stub)
            state = {"enabled": True, "apps": {}, "focused_typing": False,
                     "targets": {"unwrapped:4242:99": True}}
            with mock.patch.object(ct, "unwrapped_agents",
                                   return_value=[agent]), \
                    mock.patch.object(ct, "notify", lambda *a: None):
                ct._fire_due(ctx, state, 200.0)
                for _ in range(50):
                    if 4242 not in schedules:
                        break
                    time.sleep(0.05)
                    ct._fire_due(ctx, state, 201.0)
            self.assertEqual(calls, [1])  # socket send happened
            self.assertNotIn(4242, schedules)

    def test_tray_state_persists_noreset_cwd(self):
        # R4-L1: GUI latch evidence survives a tray restart.
        with tempfile.TemporaryDirectory() as td:
            ct.save_tray_state(td, {}, {},
                               noreset_cwd={4242: {"cwd": "/w",
                                                   "path": "/r/x"}})
            got = ct.load_tray_state(td).get("noreset_cwd")
            self.assertEqual(got, {"4242": {"cwd": "/w",
                                            "path": "/r/x"}})
            self.assertEqual(ct.classify_app(
                "codex", "codex mcp-server", True), None)
            self.assertEqual(ct.classify_app(
                "codex", "codex app-server", True), None)
            self.assertEqual(ct.classify_app(
                "codex", "codex --yolo", True), "codex")
            # R5-R5: prompt words are not subcommands
            self.assertEqual(ct.classify_app(
                "codex", "codex fix the mcp-server crash", True),
                "codex")
            # R6-2: option values are not the subcommand either
            # (Codex Desktop bundle form must stay excluded).
            self.assertEqual(ct.classify_app(
                "codex",
                "codex -c features.code_mode_host=true app-server",
                True), None)
            self.assertEqual(ct.classify_app(
                "codex", "codex -c x=1 fix the mcp-server crash", True),
                "codex")

    def test_poll_gui_thread_found_clears_latch_by_path(self):
        # R5-R4: probe found the thread but no reset: latch evidence
        # comes from the thread's own rollout path, not cwd peers.
        import types
        import unittest.mock as mock
        agent = {"pid": 4242, "app": "codex-desktop", "tty": "",
                 "comm": "codex-desktop", "cwd": "/w", "starttime": "99"}
        holder = {"resumed": False}
        stub = types.SimpleNamespace(
            USAGE_NORESET="__usage_noreset__",
            resumed_evidence_from_rollout_file=(
                lambda path: holder["resumed"]),
            find_codex_resumed=lambda *a, **k: False,
            find_codex_reset=lambda *a, **k: None)
        with tempfile.TemporaryDirectory() as td:
            seen = {"4242:99": {"__noreset_blocked__"}}
            box = {"pid": 4242, "starttime": "99", "thread_id": "t1",
                   "thread_cwd": "/w", "thread_path": "/rollout/x.jsonl",
                   "resets": None, "probe_failed": False,
                   "ambiguous": False}
            ctx = types.SimpleNamespace(
                ca=stub, schedules={}, seen_resets=seen,
                last_poll=[0.0], state_dir=td, sessions_dir=td,
                min_delay=180, max_delay=600, cwd_multi_warned={},
                gui_probe={"thread": None, "box": box},
                noreset_cwd={4242: {"cwd": "/w",
                                    "path": "/rollout/x.jsonl"}})
            state = {"enabled": True, "apps": {},
                     "targets": {"unwrapped:4242:99": True},
                     "instances": []}
            with mock.patch.object(ct, "notify", lambda *a: None):
                ct._poll_unwrapped(ctx, state, [agent], 1000.0)
            self.assertIn("__noreset_blocked__", seen["4242:99"])
            holder["resumed"] = True
            ctx.gui_probe["box"] = box
            ctx.last_poll[0] = 0.0
            with mock.patch.object(ct, "notify", lambda *a: None):
                ct._poll_unwrapped(ctx, state, [agent], 2000.0)
            self.assertNotIn("__noreset_blocked__",
                             seen.get("4242:99", set()))

    # -- several Codex windows in one directory ---------------------------

    RESET = 1700003600

    def _cli(self, pid):
        return {"pid": pid, "app": "codex", "tty": f"/dev/pts/{pid}",
                "comm": "codex", "cwd": "/w", "starttime": "99"}

    def _rollout(self, td, name, resets=None, mtime=None, **meta):
        """Rollout file; resets=None writes a normally completed turn."""
        path = os.path.join(td, f"rollout-{name}.jsonl")
        err = {"error": {"codex_error_info": "usage_limit_exceeded"}} \
            if resets else {}
        lines = [
            {"type": "session_meta", "payload": {
                "id": name, "cwd": "/w", "thread_source": "user",
                "originator": "codex-tui", **meta}},
            {"payload": {"type": "token_count", "rate_limits": {
                "primary": {"used_percent": 99.0,
                            "resets_at": resets or self.RESET},
                "secondary": {"used_percent": 47.0}}}},
            # Codex 0.180 writes this empty snapshot right before the stop
            {"payload": {"type": "token_count", "rate_limits": {
                "limit_id": "premium", "primary": None,
                "secondary": None}}},
            {"payload": {"type": "task_complete", **err}}]
        with open(path, "w") as f:
            f.writelines(json.dumps(l) + "\n" for l in lines)
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def _shared(self, td, agents, deliver=None, targets=None,
                instances=()):
        """(ctx, state, poll, fire) driving the real rollout parser."""
        import types
        import unittest.mock as mock
        ca = ct._load_wrapper_module()
        self.sent = []

        def _deliver(cwd, text, resets, thread_id=None, **k):
            self.sent.append(thread_id)
            return (deliver or "sent"), thread_id
        ca.codex_socket_deliver_default = _deliver
        ctx = types.SimpleNamespace(
            ca=ca, schedules={}, seen_resets={}, last_poll=[0.0],
            state_dir=td, sessions_dir=td, min_delay=180, max_delay=600,
            cwd_multi_warned={}, gui_probe={"thread": None, "box": None},
            noreset_cwd={}, awaiting={})
        state = {"enabled": True, "apps": {}, "focused_typing": False,
                 "instances": list(instances),
                 "targets": targets if targets is not None else {
                     f"unwrapped:{a['pid']}:99": True for a in agents}}

        def poll(now):
            ctx.last_poll[0] = 0.0
            with mock.patch.object(ct, "notify", lambda *a: None), \
                    mock.patch.object(ct, "proc_start_epoch",
                                      return_value=1000.0):
                ct._poll_unwrapped(ctx, state, agents, now)

        def fire(now):
            with mock.patch.object(ct, "notify", lambda *a: None), \
                    mock.patch.object(ct, "proc_start_epoch",
                                      return_value=1000.0), \
                    mock.patch.object(ct, "unwrapped_agents",
                                      return_value=agents), \
                    mock.patch.object(ct, "tiocsti_inject") as inject:
                for _ in range(100):
                    ct._fire_due(ctx, state, now)
                    if not any(s["fire"] <= now
                               for s in ctx.schedules.values()):
                        break
                    time.sleep(0.01)
                inject.assert_not_called()
        return ctx, state, poll, fire

    def test_shared_cwd_sends_to_stopped_thread_only(self):
        # 2026-12-31: opening a second Codex window in the directory
        # disabled scheduling, so the stopped one was never continued.
        with tempfile.TemporaryDirectory() as td:
            self._rollout(td, "stopped", self.RESET, mtime=5000)
            self._rollout(td, "idle", mtime=6000)  # newest = other window
            ctx, _s, poll, fire = self._shared(
                td, [self._cli(1), self._cli(2)])
            poll(self.RESET - 60)
            self.assertEqual([s["thread_id"] for s in
                              ctx.schedules.values()], ["stopped"])
            fire(self.RESET + 601)
            self.assertEqual(self.sent, ["stopped"])
            poll(self.RESET + 700)  # still reads stopped: never resend
            self.assertEqual(ctx.schedules, {})

    def test_shared_cwd_both_stopped_each_sent_once(self):
        # The limit is account-wide: both stop at the same resets_at.
        with tempfile.TemporaryDirectory() as td:
            self._rollout(td, "a", self.RESET, mtime=5000)
            self._rollout(td, "b", self.RESET, mtime=6000)
            agents = [self._cli(1), self._cli(2)]
            ctx, _s, poll, fire = self._shared(td, agents)
            poll(self.RESET - 60)
            fire(self.RESET + 601)
            self.assertEqual(sorted(self.sent), ["a", "b"])
            # restart + one window closed: persisted episodes still hold
            saved = ct.load_tray_state(td)["seen_resets"]
            ctx, _s, poll, fire = self._shared(td, agents[:1])
            ctx.seen_resets.update({k: set(v) for k, v in saved.items()})
            poll(self.RESET + 700)
            self.assertEqual(ctx.schedules, {})

    def test_second_window_opened_while_pending(self):
        with tempfile.TemporaryDirectory() as td:
            self._rollout(td, "stopped", self.RESET, mtime=5000)
            agents = [self._cli(1)]
            ctx, state, poll, fire = self._shared(td, agents)
            poll(self.RESET - 60)
            agents.append(self._cli(2))
            state["targets"]["unwrapped:2:99"] = True
            self._rollout(td, "idle", mtime=6000)
            poll(self.RESET - 50)
            fire(self.RESET + 601)
            self.assertEqual(self.sent, ["stopped"])

    def test_thread_left_with_new_is_not_revived(self):
        with tempfile.TemporaryDirectory() as td:
            self._rollout(td, "left", self.RESET, mtime=5000)
            ctx, _s, poll, fire = self._shared(td, [self._cli(1)])
            poll(self.RESET - 60)
            self.assertEqual(len(ctx.schedules), 1)
            self._rollout(td, "fresh", mtime=6000)  # user ran /new
            fire(self.RESET + 601)
            self.assertEqual(self.sent, [])
            self.assertEqual(ctx.schedules, {})

    def test_borrowed_reset_is_not_the_next_window(self):
        ca = ct._load_wrapper_module()
        stop = "2023-11-14T23:00:00+00:00"  # RESET - 800s

        def snap(resets):
            return {"payload": {"type": "token_count", "rate_limits": {
                "primary": {"used_percent": 5.0, "resets_at": resets}}}}
        with tempfile.TemporaryDirectory() as td:
            path = self._rollout(td, "stopped", self.RESET)
            with open(path) as f:
                rows = [json.loads(l) for l in f]
            rows.pop(1)  # started while capped: no reset of its own
            rows[-1]["timestamp"] = stop
            with open(path, "w") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
            os.utime(path, (5000, 5000))
            peer = self._rollout(td, "peer")
            with open(peer, "a") as f:
                f.write(json.dumps(snap(self.RESET + 18000)) + "\n")
            os.utime(peer, (6000, 6000))
            self.assertEqual(
                [(t[0], t[2]) for t in ca.find_stopped_threads(
                    td, "/w", 2, now=self.RESET)],
                [("stopped", self.RESET)])

    def test_window_closed_at_fire_time_reschedules(self):
        with tempfile.TemporaryDirectory() as td:
            self._rollout(td, "stopped", self.RESET, mtime=5000)
            agents = [self._cli(1), self._cli(2)]
            ctx, _s, poll, fire = self._shared(td, agents)
            poll(self.RESET - 60)
            agents[:] = [a for a in agents if a["pid"] not in ctx.schedules]
            fire(self.RESET + 601)
            self.assertEqual(self.sent, [])
            poll(self.RESET + 610)
            self.assertEqual(len(ctx.schedules), 1)

    def test_shared_cwd_never_types_into_a_pts(self):
        # The pts of the slot may show the other thread.
        with tempfile.TemporaryDirectory() as td:
            self._rollout(td, "stopped", self.RESET, mtime=5000)
            ctx, _s, poll, fire = self._shared(
                td, [self._cli(1), self._cli(2)], deliver="not_sent_safe")
            poll(self.RESET - 60)
            fire(self.RESET + 601)  # asserts tiocsti_inject not called
            self.assertEqual(self.sent, ["stopped"])
            self.assertEqual(ctx.schedules, {})

    def test_shared_cwd_refused_when_disarmed_or_wrapped(self):
        agents = [self._cli(1), self._cli(2)]
        with tempfile.TemporaryDirectory() as td:
            self._rollout(td, "stopped", self.RESET, mtime=5000)
            for kw in ({"targets": {"unwrapped:1:99": True,
                                    "unwrapped:2:99": False}},
                       {"instances": [{"app": "codex", "cwd": "/w"}]}):
                ctx, _s, poll, _f = self._shared(td, agents, **kw)
                poll(self.RESET - 60)
                self.assertEqual(ctx.schedules, {}, kw)

    def test_stopped_threads_scope(self):
        ca = ct._load_wrapper_module()
        with tempfile.TemporaryDirectory() as td:
            self._rollout(td, "abandoned", self.RESET, mtime=4000)
            self._rollout(td, "live", self.RESET, mtime=5000)
            self._rollout(td, "gui", self.RESET, mtime=6000,
                          originator="Codex Desktop")
            self._rollout(td, "sub", self.RESET, mtime=7000,
                          thread_source="subagent")

            def ids(windows, now=self.RESET):
                return [t[0] for t in ca.find_stopped_threads(
                    td, "/w", windows, now=now)]
            self.assertEqual(ids(1), ["live"])
            self.assertEqual(ids(2), ["live", "abandoned"])
            self.assertEqual(ids(1, self.RESET + 90000), [])  # >24h old

    def test_cli_latch_clears_on_own_rollout(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._rollout(td, "t", self.RESET, mtime=5000)
            ctx, _s, poll, _f = self._shared(td, [self._cli(1)])
            ctx.seen_resets["thread:t"] = {"__noreset_blocked__"}
            ctx.noreset_cwd[1] = {"cwd": "/w", "path": path,
                                  "skey": "thread:t"}
            poll(self.RESET - 60)
            self.assertIn("__noreset_blocked__", ctx.seen_resets["thread:t"])
            self._rollout(td, "t", mtime=6000)  # turn completed normally
            poll(self.RESET - 50)
            self.assertEqual(ctx.seen_resets["thread:t"], set())
            self.assertEqual(ctx.noreset_cwd, {})

    def test_headless_exec_is_not_a_window(self):
        for cmd in ("codex exec fix it", "codex -C /w exec fix it",
                    "codex -s read-only exec x"):
            self.assertIsNone(ct.classify_app("codex", cmd, True), cmd)

    def test_gui_probe_noreset_after_reset(self):
        # Once usage is allowed again the RPC epoch is the NEXT window.
        import types
        client = types.SimpleNamespace(
            call=lambda *a: {"ordinaryUsageAllowed": True, "rateLimits": {
                "primary": {"resetsAt": 9999}}}, close=lambda: None)
        stub = types.SimpleNamespace(
            CodexSocket=lambda: client,
            _stopped_candidates=lambda *a, **k: (
                ["t1"], False, {"cwd": "/w", "path": "/r"}),
            reset_from_rollout_file=lambda p: "__usage_noreset__:5")
        box = {}
        ct._gui_probe_worker(stub, "/s", "/nonexistent", 1, "9", box)
        self.assertEqual(box["resets"], "__usage_noreset__:5")

    def test_tray_state_not_rewritten_when_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            ct.save_tray_state(td, {"1:2": {3}})
            path = os.path.join(td, "tray-state.json")
            ino = os.stat(path).st_ino
            ct.save_tray_state(td, {"1:2": {3}})
            self.assertEqual(os.stat(path).st_ino, ino)
            ct.save_tray_state(td, {"1:2": {4}})
            self.assertEqual(ct.load_tray_state(td)["seen_resets"],
                             {"1:2": [4]})

    def test_deliver_no_method_available(self):
        import shutil
        if shutil.which("ydotool") or os.access("/dev/uinput", os.W_OK):
            self.skipTest("a focused-window method exists on this host; "
                          "refusing to fire real keystrokes in tests")
        # L6: deliver_to_window deleted (typed without a focus check);
        # exact delivery alone returns None here.
        self.assertIsNone(
            ct.deliver_exact("/dev/pts/nonexistent", "x"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
