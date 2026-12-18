# <img src="overseer.svg" width="40" alt=""> Overseer

A small always-on-top window that lists your running AI coding sessions, shows which one is working, which one waits for you, and how long each one has been idle. Click a row to jump to its terminal tab or app window. Linux only.

<img src="docs/explainer.png" width="800" alt="What Overseer does: one small board for every AI coding session you have running">

**Read-only\*.** Overseer only reads what the tools already leave on disk: it never types into a session, sends no prompt and makes no network call. The real window: [Screenshots](#screenshots).

\* Two exceptions: **Close session…** in the right-click menu stops a session (it asks first, then sends SIGTERM), and in GNOME Terminal a click briefly marks the tab's title: see [GNOME and Wayland](#gnome-and-wayland).

## Supported tools

| Tool | What is listed | A click opens |
|---|---|---|
| Claude Code | CLI sessions, background sessions, the Code tab of the Claude desktop app | its terminal; in the app, the right session |
| Codex | CLI sessions, the ChatGPT desktop app | its terminal; in the app, the right thread |
| OpenCode | TUI sessions | its terminal |
| Hermes | CLI sessions (profile and title), the Hermes desktop app | its terminal; in the app, the right conversation |
| Antigravity | CLI sessions (`agy`), the Antigravity desktop app | its terminal; the app window |

Your tool is missing? Ask your coding agent to add it and open a PR.

Which tab of which terminal comes up: [Clicks](#clicks-terminals-and-apps).

## Install

Linux with a desktop (GTK 3), Python 3.10 or newer (the config file needs 3.11).

```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-atspi-2.0 xdotool x11-utils libglib2.0-bin xdg-utils libnotify-bin git
git clone https://github.com/AIverflow/overseer.git
cd overseer
python3 overseer.py
```

The first three packages are the board; the others make clicks and notifications work. Without one of them the board still runs, and a click says which package is missing. On GNOME Wayland, add one small extension: [GNOME and Wayland](#gnome-and-wayland).

To start it with your session, add `python3 /path/to/overseer/overseer.py` to your desktop's startup applications.

## Where to read next

- [Reading the board](#reading-the-board): colours, signs, timers, mouse, minimal mode
- [Clicks: terminals and apps](#clicks-terminals-and-apps): what a click selects, kitty setup, adding your terminal
- [GNOME and Wayland](#gnome-and-wayland): the extension, staying on top, GNOME Terminal tabs
- [Config](#config): colours, fields, hiding idle sessions, prompt cache rules
- [Limits](#limits): what does not work
- [Account limits bar](#account-limits-bar-optional): your Claude 5 h and weekly usage in the title bar
- [Command line](#command-line): `--list` and the options
- [Files and uninstall](#files-and-uninstall)
- [CHANGELOG.md](CHANGELOG.md): what changed in each version

## Reading the board

An empty board means no session is running: start one and its row appears within 10 s. Servers and gateways (`hermes gateway`, `opencode serve`) are not sessions and are not listed.

Each row: the **timer** on the left; then the session name, the share of the last 30 min spent working, the uptime and the model, provider first (`anth opus-5-5`). Below: folder and git branch, memory, turns, context size, and a 30-min timeline of the context.

| Colour / sign | Meaning |
|---|---|
| blue `busy` | the agent is working |
| green → yellow → red → brown | idle time: yellow at 5 min, red at 1 h, then darker |
| purple `?` | the agent waits for you; click the `?` to see what for |
| yellow `⚠` | an API error in the last 30 min; click it to read it |

A desktop notification pops up when a session finishes or starts waiting for you.

**Timer modes** (right-click > Timer): `age`, the default, shows the idle time. `countdown` and `underline` show an estimate of the prompt cache left (`●` warm, `○` cold, italic = no data). It is only an estimate, see [Prompt cache](#prompt-cache).

**Mouse:**

- Click a row: its terminal tab, pane or app window comes to the front.
- Right-click a row: hide it until its process ends; name the window of its terminal; **Close session…** (CLI rows only: it asks, then sends SIGTERM).
- Right-click the list: Minimal, Theme, Timer, Edit config…, Show hidden sessions.
- **◐** picks one of 8 themes, **▭** switches to minimal mode (one line per session). Ctrl+wheel or Ctrl +/-/0 zooms.

Every choice made by clicking is kept across restarts.

## Clicks: terminals and apps

A click can select a tab only in a terminal that says which process runs in which tab:

| Where the session runs | What a click does | Needs |
|---|---|---|
| tmux, in any terminal | selects the window and pane, raises the window | `tmux` |
| kitty | selects the tab, raises the window | remote control on, see below |
| herdr | selects the pane | nothing |
| Konsole | selects the tab, raises the window | `gdbus` |
| GNOME Terminal | selects the tab, raises the window | see [GNOME and Wayland](#gnome-and-wayland) |
| any other terminal | raises the window only | a PR, see below |

GNOME Terminal, tmux and kitty are what we run and test. Everywhere else the click raises the window and the title bar says `window only, no tab`.

**kitty** needs its remote control on, in `~/.config/kitty/kitty.conf` (then restart kitty):

```conf
allow_remote_control socket-only
listen_on unix:/tmp/kitty-{kitty_pid}
```

Without those two lines a click only raises the window and the title bar says `needs kitty r-c`.

**One terminal, several windows.** kitty says which window holds the tab. VS Code (and its forks) windows are told apart by the folder in their title. For anything else, right-click the row > **Window of this terminal ▸** once: the choice is kept per tab. The title bar says which window came up: `ok (win 2/3)`.

**Desktop apps** show one window for all their sessions; a click opens the right one when the app has a link for it:

| App | A click | Link | Tested on |
|---|---|---|---|
| Claude desktop (Code tab) | opens the session | `claude://code/continue?session=local_<id>` | 5.11492.5 |
| ChatGPT desktop (Codex) | opens the thread | `codex://threads/<id>` | 26.1117.31558 |
| Hermes desktop | opens the conversation | `hermes://open/<session id>`, passed to the running app by starting its binary again | v0.23.5 |
| Antigravity | raises its window | no per-conversation link yet | not tested |

Tested on Ubuntu 24.04. Any other app: its window comes up. Another app version, or a link we do not use: a PR is welcome (set `url=` on its row, see `codex_row`).

### Adding your terminal (PRs welcome)

A terminal can be supported when it exposes an environment variable naming its tab or pane (read from `/proc/<pid>/environ`) and a command or D-Bus call that selects it, as kitty does.

In `overseer.py`: write `focus_<terminal>(pid)` next to `focus_kitty` returning `(pid_to_raise, status)` (`None` = not in that terminal; never report success when only the window came up), add its status (under 22 characters) to `STATUS_HELP`, call it in `focus_session` before `focus_konsole`, add a test class, and say which terminal version you tested.

Not in yet: WezTerm (no stable release since feb 2024), zellij, foot and alacritty (no tabs: tmux covers them), GNOME Console, Ghostty and Ptyxis (no channel to select a tab).

## GNOME and Wayland

Everything specific to GNOME and Wayland is here.

**Staying on top.** A native Wayland window cannot stay above the others, so on Wayland Overseer restarts itself on XWayland. `OVERSEER_BACKEND=wayland` keeps it native; it then drops behind other windows. With no XWayland at all, it cannot stay on top.

**Clicks on Wayland.** Wayland lets no application raise another one's window. On GNOME (45 to 51; 46 tested), install the extension once:

```bash
cp -r gnome-extension ~/.local/share/gnome-shell/extensions/overseer-focus@aiverflow.github.io
# log out and back in, then:
gnome-extensions enable overseer-focus@aiverflow.github.io
```

Without it, a click on a native Wayland window says what to install. Windows running on XWayland are raised with `xdotool`. On KDE the click needs `kdotool`, on sway `swaymsg`, on Hyprland `hyprctl`.

**GNOME Terminal tabs.** GNOME Terminal does not say which tab runs which process. To find it, Overseer puts a temporary mark in that tab's title, raises the window and selects the tab that bears it (through the accessibility bus, `gir1.2-atspi-2.0`, on in every GNOME session), then restores the title, all within a fraction of a second. This is the other exception to read-only: only the tab's title is touched, never what the session reads. It works on X11 and Wayland, in terminals built on VTE; tmux inside GNOME Terminal also selects the pane.

## Config

`~/.config/overseer/config.toml` is created with comments on first run (right-click > **Edit config…** opens it) and reloaded live. Colours are `#rrggbb`. A mistake shows `config error` in the title bar. Python 3.10 ignores the file.

What you type is in `config.toml`; what you pick by clicking (theme, timer, minimal, hidden sessions, windows) is kept in `state.json` next to it.

| Section | What it sets |
|---|---|
| `[colors]` | `steps`: `[idle minutes, colour]`, faded in between; `busy`, `waiting` colours |
| `[fields]` | each field on/off: `provider`, `model`, `uptime`, `busy`, `folder`, `branch`, `memory`, `turns`, `context`, `percent`, `chart`; `align = "left"` or `"right"` |
| `[hide]` | `after`: hide idle sessions after N minutes (0 = never) |
| `[minimal]` | what one line shows in minimal mode: `timer`, `logo`, `name`, `provider`, `model`, `sign` |
| `[timer]` | `countdown_steps`: `[minutes of cache left, colour]` for the countdown and underline modes |
| `[cache]` | `[[cache.rules]]`: the prompt-cache lifetime per model, see below |

### Prompt cache

The countdown and underline timers estimate when each session's prompt cache goes cold, from what each tool leaves on disk:

| Tool | Time left comes from | Kind |
|---|---|---|
| Claude Code | the cache tier in the transcript (1 h or 5 min), from the last reply | read |
| Hermes | Hermes's prompt-cache clock in its database; Hermes can also refresh its cache on its own, which Overseer does not see yet | read, partly |
| Codex | 30 min after the last reply | assumed |
| OpenCode | 5 min after the last reply for Claude models, 30 min for others | assumed |
| no data | the timer shows the idle time in italic | unknown |

A `[[cache.rules]]` block overrides it for matching sessions; first match wins. `model` and `provider` (optional) are regexes; `ttl` is in minutes from the last reply:

```toml
[[cache.rules]]
model = "deepseek"
provider = "^deepseek$"
ttl = 240
```

## Limits

| Case | What happens |
|---|---|
| Not Linux | does not run (reads `/proc`) |
| Sessions inside Docker or another container | ignored |
| "Waits for you" for Hermes and OpenCode | a guess from the last messages; can be wrong |
| Prompt cache timers | estimates; Hermes's own cache refresh is not seen |
| Claude background session moved to another console | after a Claude update, the click may go to the old console |
| Tool updates | Overseer reads files the tools do not document; after a tool update its rows can disappear and the title bar shows `<tool>: read error` until Overseer is updated. The other tools still show |

## Account limits bar (optional)

The title bar can show your Claude account limits: the 5 h window, the weekly window, and the share of the week already gone. Without data, the bar is hidden.

Claude Code only gives these numbers to its status line script. Add this to `~/.claude/statusline.sh`, right after the script reads stdin into `$input` (needs `jq`):

```bash
if echo "$input" | jq -e '.rate_limits' >/dev/null 2>&1; then
  mkdir -p ~/.cache/overseer
  echo "$input" | jq -c '{updated: now, rate_limits: .rate_limits}' > ~/.cache/overseer/limits.json.tmp \
    && mv ~/.cache/overseer/limits.json.tmp ~/.cache/overseer/limits.json
fi
```

The file refreshes while a Claude session redraws its status line; numbers older than 10 min say "as of Xm ago". Turn it off: delete those lines, or start with `--no-limits`. Codex: not supported yet.

## Command line

`python3 overseer.py --list` prints the sessions once, with no window: handy for scripts, agents and bug reports.

| Option | Default | Effect |
|---|---|---|
| `--list` | | print the sessions once and exit |
| `--theme NAME` | last one picked | start with this theme |
| `--interval N` | 10 | refresh every N s |
| `--warn N` / `--limit N` | config (300 / 3600) | yellow / red level after N s idle |
| `--no-notify` | | no desktop notification |
| `--no-limits` | | hide the account limits bar |
| `--next` | | focus the session waiting for you, else the one closest to losing its cache, and exit |
| `--focus PID` | | focus the terminal tab or app window of process PID and exit |
| `--uninstall` | | list every file Overseer put on this machine, ask, then remove them |
| `--yes` | | with `--uninstall`: do not ask |
| `--version` | | print the version |
| `--help` | | all options |

## Files and uninstall

| What | Where | Written by | `--uninstall` removes it |
|---|---|---|---|
| config | `~/.config/overseer/config.toml` | Overseer (template on first run), then you | yes, the whole folder |
| saved choices | `~/.config/overseer/state.json` | Overseer, on each click | yes, with the folder |
| cache: art | `~/.cache/overseer/art/` | Overseer, at each start (theme textures) | yes, the whole cache folder |
| cache: limits | `~/.cache/overseer/limits.json` | your status line script | yes, with the cache folder |
| autostart | `~/.config/autostart/overseer.desktop` | you | only if its `Exec=` line runs `overseer.py` |
| GNOME extension | `~/.local/share/gnome-shell/extensions/overseer-focus@aiverflow.github.io/` (or `overseer-focus@theo/`, its old name) | you | yes, after disabling it |
| status line lines | `~/.claude/statusline.sh` | you | no: it prints a hint |
| the clone | the folder with `overseer.py` | you | no: it prints the path |

With `OVERSEER_CONFIG` set to a config file, its folder is the config folder; if that folder is not named `overseer`, `--uninstall` removes only `config.toml` and `state.json` in it.

```bash
python3 overseer.py --uninstall        # lists what exists, asks first
python3 overseer.py --uninstall --yes  # no question
```

Close Overseer first; remove the status line lines and the clone yourself, as the hints say.

## Screenshots

The board on invented sessions (`docs/demo.py`), dark theme:

<img src="docs/screenshot-dark.png" width="760" alt="Overseer, dark theme: eight sessions across Claude Code, Codex, OpenCode and Hermes, busy, waiting and idle">

Minimal mode, one line per session:

<img src="docs/screenshot-minimal.png" width="520" alt="Overseer in minimal mode: one line per session">

Themes terminal-light and crt:

<img src="docs/screenshot-light.png" width="760" alt="Overseer, terminal-light theme">

<img src="docs/screenshot-crt.png" width="760" alt="Overseer, crt theme">

## License

MIT, see `LICENSE`.
