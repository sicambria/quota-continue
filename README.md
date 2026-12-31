# quota-continue

Auto-type `continue` into an AI-agent terminal **3–10 minutes (random) after
its usage-limit reset**, on Linux/Wayland/GNOME. Codex (CLI + GUI), Claude Code (CLI + GUI) and
OpenCode (CLI + Desktop) are configurable individually; a tray app shows
state, per-app/per-window toggles, and the next scheduled continue.

```bash
git clone https://github.com/sicambria/quota-continue.git
cd quota-continue
./continue-agent -- codex --yolo     # instead of plain: codex --yolo
./continue-agent -- claude           # only needed if native auto-continue is off
```

No dependencies beyond Python 3.11+ stdlib (tray: Gtk3 + libayatana-appindicator).

Nothing changes on screen. At reset + random 180–600s the wrapper writes
`continue\r` to the agent's pty and the live session carries on. Keypresses
from you while a fire is pending cancel it. Schedule/fire/cancel events go to
`~/.local/state/continue-agent/continue-agent.log` and a desktop notification.

## Why a pty wrapper (research findings)

Verified on this machine: Ubuntu 26.04, GNOME/Mutter Wayland, Ptyxis terminal,
Codex CLI 0.180.0, Claude Code 2.1.358.

| Existing option | Verdict here |
|---|---|
| Claude Code native auto-continue (≥2.1.234) | Already covers Claude (2.1.358 installed). Codex has no equivalent — open feature request. |
| `wtype` (virtual-keyboard protocol) | Dead: Mutter doesn't implement `zwp_virtual_keyboard_v1` ("Compositor does not support the virtual keyboard protocol"). |
| `ydotool`/`dotool` (uinput) | Works, but types into the *focused* window. GNOME offers no usable window targeting (Shell `Eval` returns `(false, '')`, no wlr-foreign-toplevel) → wrong-window hazard, needs daemon+udev setup. Built-in uinput verified end-to-end against LibreOffice Writer (focus-detect → type → AT-SPI read-back). |
| `xdotool`/XTest | X11 only; Ptyxis is native Wayland, invisible to XWayland. |
| TIOCSTI injection into `/dev/pts/N` | `dev.tty.legacy_tiocsti=0` (verified). Re-enabling needs root sysctl = global security downgrade. |
| tmux + `at` + `send-keys` (sderev.com note; several GitHub projects) | Sound approach, but agent must start inside tmux (not installed here) and you lose your normal terminal. |
| Quit + `sleep; codex resume --last "continue"` (DEV.to, 2026-12-29) | Simple and real, but needs manual quit+paste per incident and restarts the TUI instead of typing into the live window. Covered below as fallback. |
| Orchbee app | GUI orchestrator that does this among many things; heavyweight for one job. |

A pty wrapper side-steps all of it: no compositor protocol, no focus, no
synthetic keystrokes — the wrapper *is* the terminal the agent talks to, so
writing "continue" to it works in a background tab on any Wayland compositor.

## How it detects the reset

1. **Codex session file (exact):** polls `~/.codex/sessions/**/rollout-*.jsonl`
   for the file whose `session_meta.cwd` matches your cwd, touched after the
   wrapper launched, and whose newest evidence stops at the **primary
   (5-hour) window**: either `used_percent >= 100`, or the latest
   `task_complete` error is `usage_limit_exceeded` (real stops occur at
   95–99% or with no primary snapshot). Weekly-only caps don't trigger.
   Several *unwrapped* Codex windows in one directory are fine: the tray
   looks at as many of the newest sessions there as windows are open, and
   sends to each stopped session by its exact thread id (never by typing
   into a terminal). This needs all of those windows armed, because a
   session cannot be traced back to its window. If you leave a stopped
   session with `/new`, it can still count among the newest ones.
   When a *wrapped* session shares the directory with another Codex,
   session-file scheduling pauses for both; the wrapper then relies on
   its own terminal output.
   Codex writes the exact `resets_at` epoch there — e.g. the session capped
   today has `resets_at` epoch — the printed "try again at 11:14 PM"
   notice is that epoch truncated to the minute.
2. **Terminal output (fallback):** ANSI-stripped output is scanned per app
   (Codex: "try again at H:MM", Claude: "session limit ... resets H:MM")
   with "limit" nearby and the notice at the tail of recent output. The
   printed minute is truncated (true reset up to 59s into it), so fire
   time = minute + 59s + random delay.

For Codex, a send happens **only if the session is still stopped by the
5-hour limit at fire time**: fires are re-verified against the newest
primary window (manual resume or an already-rolled window skips the send;
socket outcomes active/ambiguous/unknown/retry never fall through to typing),
and any keypress in a wrapped terminal cancels a pending fire. Claude
re-verifies at fire time against its newest transcript entry for the cwd;
OpenCode cancels if substantial new output arrived since the notice.
Neither has Codex's exact session-file re-verification.
`--at` and tray `--send-test` are explicit manual overrides (`--at`
still skips on positive evidence the session already resumed — see
Notes).

**No infinite continue**, even if the session doesn't resume after a send:
exactly one send per limit episode (unified across detection sources),
including stops with no `resets_at` — those re-arm only after the session
shows resumed/uncapped again, so a failed send that re-stops cannot loop
hourly. Output-triggered sends lock out for 1 hour (cleared early when
the session file shows uncapped), there is a hard cap of 200 sends per
wrapper run, and a one-shot check 180s after a session-file send
*notifies* "still stopped — not retrying" instead of resending. Next
legitimate window (new `resets_at`) re-arms normally.

Fire time = reset + `random(180, 600)` seconds by default. Override with
`--min-delay-seconds` / `--max-delay-seconds`.

## Usage

```bash
./continue-agent -- codex --yolo
./continue-agent --min-delay-seconds 60 --max-delay-seconds 120 -- claude
./continue-agent --at 23:14 -- codex        # also fire at a known clock time (early typing still re-arms it; see Notes)
./continue-agent --no-session-file -- codex # output-text detection only
```

Options: `--message` (default `continue`), `--at HH:MM[:SS]`,
`--sessions-dir`, `--no-notify`.

## Tray app (`continue-tray`)

```bash
./continue-tray            # or autostart, see below
```

Top-bar icon shows state: `emblem-ok` + next-fire time label when enabled,
`emblem-unavailable` when disabled. Menu:

- **Enabled** — global toggle (file `~/.local/state/continue-agent/enabled`).
  Wrappers poll it every 2s; turning it off cancels pending fires.
- **Message…** — dialog to change the text sent at reset (stored in
  `~/.local/state/continue-agent/config.json`, default `continue`; wrappers
  re-read it live). Equivalent CLI: `./continue-tray --message "keep going"`.
  A wrapper's `--message` flag overrides the config for that launch only.
- **Apps** — enable/disable each app independently: **Codex CLI**,
  **Codex GUI**, **Claude Code CLI**, **Claude GUI**, **OpenCode CLI**,
  **OpenCode Desktop**. Stored under
  `"apps"` in `config.json`; each app may also override `message`,
  `min_delay_seconds`, `max_delay_seconds`. Priority for message:
  wrapper `--message` > per-app message > global message > `continue`.
  CLI: `./continue-tray --app claude --disable`,
  `./continue-tray --app codex --message "go codex" --min-delay-seconds 60`
  (`--message ""` clears an override). Disabled apps never schedule, in
  wrappers or in the tray's unwrapped mode. Detection: terminal agents by
  pts; OpenCode Desktop is the pts-less OpenCode GUI (Electron helper
  processes and `opencode serve`/daemons are excluded). Unwrapped
  scheduling exists only for Codex (exact `resets_at`); wrap Claude/
  OpenCode launches through `continue-agent` for their output-text
  detection. Codex GUI is scheduled automatically like Codex CLI
  (socket, below); other Desktop apps deliver via focused-window
  typing only (explicit `--send-test`).
- **Windows** — choose which app window takes input, per window:
  - *Wrapped* agents (launched via `continue-agent`): check = armed to
    receive `continue` through its pty (`targets.json` by wrapper pid).
    Unchecking disarms just that window; others keep working.
  - *Unwrapped* agents (plain `codex`/`claude` found in `/proc` with a pts,
    e.g. already-running windows): check to arm. The tray then schedules
    from that agent's Codex session file (cwd-matched, same random delay)
    and delivers at fire time by, in order:
    1. **Codex app-server socket** (`~/.codex/app-server-control/…sock`,
       `turn/start` on the exact stopped thread, stable
       `clientUserMessageId` per thread+reset (server dedupe is not
       relied on for safety), bounded 60s retries while
       `ordinaryUsageAllowed=false`) — exact, no focus/root/sysctl;
    2. TIOCSTI into the agent's pts (exact window; needs
       `dev.tty.legacy_tiocsti=1` — and on kernel 7.0 here it *still*
       EPERMs for non-ancestor processes: ptrace-relation to the pts
       owner is required, so only the agent's own shell can inject);
    There is deliberately **no automatic focused-window fallback** at
    fire time: scheduled targets are Codex CLI (pts; the AT-SPI gate
    matches the terminal emulator, not the tab) or Codex GUI (a known
    exact thread), so focused typing (`ydotool`/built-in uinput) is
    only ever used by explicit `--send-test`, gated on AT-SPI verifying
    an ACTIVE frame for the target pid (re-verified before typing and
    again before Enter), unlocked session, and layout-typable text.
    Kill switch: config `"focused_typing": false` /
    `--no-focused-typing`.
    If no exact path works it logs/notifies a failure instead of typing
    somewhere random. Agents with no pts (daemons/helpers) are not
    listed (OpenCode Desktop excepted: GUI, send-test only).
    Wrapped mode (pty) is unaffected by all of this — it remains the
    primary delivery path, with the socket used first for Codex.
    Codex GUI shares the Codex app-server socket (exact-thread delivery,
    scheduled automatically like Codex CLI). Claude GUI/OpenCode Desktop
    have no automatic schedule source: they deliver only via explicit
    `--send-test`. Focused typing (send-test only) is **on by default**
    (AT-SPI-gated, with a 10s warning delay on the tray path; kill
    switch above).
    Their embedded CLIs also have native auto-continue upstream.

The tray also **auto-restarts itself** whenever `continue-tray` or
`continue-agent` changes on disk (syntax-checked, deferred while a send
is pending; schedules/episodes persist across the restart in
`tray-state.json`). Wrapped sessions keep running their loaded version
and get a one-time notification to restart when convenient.

Headless control also works: `./continue-tray --state` (JSON: enabled,
message, targets, wrapped instances, unwrapped agents, next fire), `--enable`,
`--disable`, `--message TEXT`, and `--send-test PID` (deliver the configured
message to one agent window right now; prints the method used —
`codex-socket`, `tiocsti`, `ydotool-focused`, `uinput-focused`, or
`null`/`limited`/`active` with exit code 1).

Autostart (systemd user service — starts at login, restarts on crash,
and the tray live-restarts itself on repo updates):

```bash
cp continue-tray.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now continue-tray.service
```

The unit's `ExecStart` assumes the repo lives at `~/git/quota-continue`
(adjust the path if you cloned elsewhere). To run the agent wrappers from
anywhere, also symlink the binaries: `ln -s "$PWD/continue-agent"
"$PWD/continue-tray" ~/.local/bin/`.

After a reboot everything resumes without manual steps: config, toggles
and schedules persist; previously armed unwrapped windows re-arm
automatically by app+cwd identity (`auto_arm` in config.json, set when
you arm a window in the tray menu); wrapped launches are recorded and
offered one-click relaunch in the tray Windows menu (with a one-time
post-boot notification). Relaunching the agents themselves after a
reboot is the only manual step — their processes don't survive one.

Notes:

- The agent must be launched *through* the wrapper from the start for the
  exact (pty) delivery path — a running terminal window can't be retrofitted
  except via the tray's unwrapped mode above or the fallback below.
- Cancel-on-type: any keypress while a fire is pending cancels it (the keypress
  still reaches the agent). This prevents double-`continue` if you resume by hand.
  Exception: an `--at` fire more than 2 minutes away re-arms automatically
  after early typing (explicit clock times survive typing your first
  prompt); within 2 minutes of the `--at` time, a cancel sticks. At fire
  time `--at` skips only on positive evidence the session already
  resumed (or a different window, or an episode already sent): with no
  evidence either way — shared cwd, pre-launch rollout — it sends. An
  early NORESET guess that failed does not destroy the `--at`.
- Unsent draft: if text (2+ chars) sits half-typed in the input box at fire
  time, the send defers in 60s steps (up to 6) instead of appending after
  your text. A single stray keypress (e.g. an approval `1`/`y`) does not
  count as a draft. If a real draft survives 6 defers the send is dropped
  with a notification — send `continue` yourself when ready.
- Repeated 5h limits re-arm automatically (weekly-only caps don't trigger).
- Keep the machine awake; after a suspend the wall-clock fire happens on wake.

## Fallback: agent already running in a window

Quit Codex in that window (`/quit`), then run this whole block in the
same shell (the subshell keeps its `exit` from closing your shell):

```bash
(
r=$(python3 -c '
import glob,json,os,time
fs=sorted(glob.glob(os.path.expanduser("~/.codex/sessions/**/rollout-*.jsonl"),recursive=True),key=os.path.getmtime,reverse=True)
for p in fs:
    try: lines=open(p).read().splitlines()
    except OSError: continue
    if not lines: continue
    try: meta=json.loads(lines[0]).get("payload") or {}
    except ValueError: continue
    if (meta.get("cwd") or os.getcwd()) != os.getcwd(): continue
    # newest cwd-matching session only: decide from this file alone
    prim=None; stopped=False; decided=False
    for line in reversed(lines):
        try: pl=json.loads(line).get("payload") or {}
        except ValueError: continue
        if not isinstance(pl,dict): continue
        if not decided and pl.get("type")=="task_complete":
            err=pl.get("error")
            info=err.get("codex_error_info") if isinstance(err,dict) else err
            stopped = info=="usage_limit_exceeded"; decided=True
        rl=pl.get("rate_limits") or {}
        pr=rl.get("primary") if isinstance(rl,dict) else None
        if prim is None and isinstance(pr,dict) and pr.get("resets_at"):
            prim=pr
        if decided and prim is not None: break
    used=prim.get("used_percent") if prim else None
    capped = stopped or (isinstance(used,(int,float)) and used>=100)
    resets=prim.get("resets_at") if prim else None
    if capped and isinstance(resets,(int,float)) and resets>time.time():
        print(int(resets))
    break
')
[ -n "$r" ] || { echo "no capped Codex session found for this cwd"; exit 1; }
d=$((180 + RANDOM % 421)); s=$((r + d - $(date +%s))); [ $s -lt 5 ] && s=5
echo "resuming in ${s}s"
sleep $s; codex resume --last "continue"
)
```

Only the newest session for this cwd is consulted (an older capped
file cannot trigger an immediate resume), and its reset must still be
in the future.

This waits until `resets_at` + random 3–10 min, then reopens the last Codex
session (same cwd) and sends `continue` as its initial prompt.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

134 tests: time/session parsers, 5h-only gating, no-infinite-send guarantees, delay bounds, per-app classification/config, socket-delivery logic, tray fire-path delivery/retry/stale-target,
tray state/targets/agent detection, TIOCSTI/uinput graceful failure, plus
integration tests driving the wrapper and a fake agent through real ptys
(auto-fire at reset, cancel-on-input, tray disable/enable, per-window and
per-app disarm/arm). Stdlib only, no dependencies. Tray GUI validated live
against GNOME's StatusNotifierWatcher
(`/org/ayatana/NotificationItem/continue_agent_tray`).

## License

GPLv3 — see [LICENSE](LICENSE).

Enable the pre-push test hook in your clone:

```bash
git config core.hooksPath .githooks
```
