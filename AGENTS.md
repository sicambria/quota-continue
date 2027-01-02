# AGENTS.md: quota-continue

Types `continue` into an AI-agent terminal after its usage limit resets, on Linux with Wayland and GNOME. `README.md` describes the behavior people rely on.

## Layout

- `continue-agent`: the command-line wrapper and watcher (Python, standard library only).
- `continue-tray`: the tray app, with `continue-tray.service` for the user session.
- `tests/`: unit tests for both.

## Care points

- Typing into the wrong window can harm someone's work. When the target is uncertain, do nothing and say so.
- Tests use temporary state and never type into real windows.
- Runtime state files are ignored by Git and stay that way.

<!-- standards-global:begin (synced; improve the source instead) -->
## Shared workflow

This section is synced from the shared standards; please improve it there. Decisions recorded in this repository take precedence. Full text: `docs/standards/global/sota-project-workflow.md`.

1. **Orient:** read this file, the roadmap (`ROADMAP.md`) and the decisions (`docs/decisions`). Check `git status`; leave changes you did not make in place.
2. **Plan:** non-trivial work gets a short plan in `docs/plans` with done-criteria.
3. **Work:** make the smallest complete change. Use a worktree for parallel or risky work.
4. **Check:** run `sh scripts/local-ci.sh`. It limits itself to this machine's free memory and processors. Report failures and skipped checks plainly.
5. **Review:** larger changes get a fresh review by someone who did not write them.
6. **Commit:** commit green work to the local default branch, with hooks active.
7. **Tidy:** update the roadmap, record decisions, remove merged branches and worktrees.

Push, open a pull request, or publish only when the owner asks for it. Local checks are the authoritative gate; hosted CI is started by hand.
<!-- standards-global:end -->
