# sessiontop

htop for coding-agent sessions: CPU, memory and running commands, grouped by
[Claude Code](https://claude.com/claude-code) session instead of by process.

![sessiontop showing several Claude Code sessions](docs/screenshot.png)

- Short command summaries instead of long paths
- Sub-agents that run in their own worktree are labelled with their task
- CPU and memory gauges, running time, arrow-key scrolling
- Optional: one row per session in KDE System Monitor

Not affiliated with Anthropic.

## Requirements

Linux and Python 3.11+, no packages. The System Monitor rows also need a
systemd user session, cgroup v2 and KDE Plasma, with Claude Code running in a
supported terminal.

Tested on Fedora 44, Plasma 6.7, Ghostty. The other terminals the service
looks for (Konsole, Yakuake, kitty, Alacritty, WezTerm, foot, and the VTE,
Ptyxis and tmux scopes) are untested. VS Code terminals and SSH logins are not
grouped.

## Install

With [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/):

    uv tool install git+https://github.com/gpserger/sessiontop
    pipx install git+https://github.com/gpserger/sessiontop

Then, for the System Monitor rows (optional):

    sessiontop service install

To upgrade, then restart the service so it runs the new code:

    uv tool upgrade sessiontop       # or: pipx upgrade sessiontop
    sessiontop service install

To uninstall, remove the service first, then the tool:

    sessiontop service remove
    uv tool uninstall sessiontop     # or: pipx uninstall sessiontop

If you uninstalled the tool first, remove the service by hand:

    systemctl --user disable --now sessiontop
    rm ~/.config/systemd/user/sessiontop.service
    systemctl --user daemon-reload

## Use

    sessiontop           live view (arrows scroll, f full commands, q quit)
    sessiontop --once    one snapshot
    sessiontop ungroup   reverse the grouping (remove the service first)

If you set `CLAUDE_CONFIG_DIR`, the service does not see your shell's exports.
Add it with `systemctl --user edit sessiontop`:

    [Service]
    Environment=CLAUDE_CONFIG_DIR=/path/to/dir

Then run `systemctl --user restart sessiontop`.

## What the service does

Every 5 seconds it moves each session's live processes out of the terminal's
cgroup into a scope under `app-claude.slice`. Those processes no longer have
whatever limits or settings the terminal's scope had. `ungroup` moves them back
to the scope they came from, or to another terminal's scope if that one is
gone. Processes that started inside a group after it was made follow their
parent.

## Limits

- Command arguments are shown as they are, including any passwords or tokens
  in them. Check before sharing a screenshot.
- Non-ASCII characters in session names show as `?` in System Monitor.
- Sessions are read from `~/.claude/sessions/`, which is internal to Claude
  Code and can change between versions.
- Codex shows as a single row in the terminal view and is not grouped.
- Commands that start and finish between two samples are not counted.
