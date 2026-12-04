# Overseer

A small always-on-top window that lists your running AI coding sessions (Claude Code, Codex, OpenCode, Hermes), shows which one is working, which one waits for you, and which one is about to lose its prompt cache. Click a row to jump to its terminal or app window.

![Overseer, dark theme](docs/screenshot-dark.png)

**Read-only.** Overseer only reads the files and processes the tools already leave on disk. It never writes to a session, sends no prompt, kills nothing and makes no network call. The only thing it changes is the focus: a click brings another window or tab to the front.

## Install

Linux only, with a desktop (GTK 3). Tested on Ubuntu with X11 and with GNOME 46 on Wayland.

```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 xdotool x11-utils libglib2.0-bin xdg-utils libnotify-bin git
git clone https://github.com/AIverflow/overseer.git
cd overseer
python3 overseer.py
```

No pip package, no other dependency. Without one of the helper tools the board still runs: a click on a row says which package is missing.

### Wayland

Two things that work on X11 do not work on Wayland, and Overseer handles both:

- **Always on top.** A native Wayland window cannot ask to stay above the others. Overseer therefore restarts itself on GTK's X11 backend (XWayland) when it starts on a Wayland session — an X11 window keeps `_NET_WM_STATE_ABOVE`, which GNOME, KDE and sway honour. Set `OVERSEER_BACKEND=wayland` to stay on Wayland (the board then drops behind other windows).
- **Click to focus.** Wayland gives an application no way to raise another application's window. On GNOME, install the small extension in `gnome-extension/`: it receives the click over the session bus and raises the window from inside the Shell.

```bash
cp -r gnome-extension ~/.local/share/gnome-shell/extensions/overseer-focus@theo
gsettings set org.gnome.shell enabled-extensions "$(gsettings get org.gnome.shell enabled-extensions | sed "s/]$/, 'overseer-focus@theo']/")"
# then log out and back in (a Shell extension cannot be loaded in a running Wayland session)
```

Without the extension the board still works; a click on a session that runs in a native Wayland window says what to install. The extension answers on `io.github.aiverflow.OverseerFocus` and, for a board installed before that name, on `org.overseer.Focus`. Only processes of your own session user can reach the session bus, and those can raise their own windows anyway. Windows that run on XWayland (VS Code, Electron apps, xterm) are raised with `xdotool` and need nothing more. On KDE the click needs `kdotool`; on sway `swaymsg` and on Hyprland `hyprctl`, both already installed.

When one process owns several windows — every GNOME Terminal window, and all the OS windows of a single-instance kitty — a pid alone does not say which window to raise. The extension therefore takes a window number as well: kitty numbers its OS windows in creation order and Overseer passes the one holding the tab. When nothing names the window (GNOME Terminal), Overseer remembers the window it found for that session and raises that same one on every click, so a click never wanders off to another window; the title bar says which one came up (`ok (win 2/2)`, `win 2/2, no tab`). The first click guesses from the order the sessions started, the oldest one sitting in the first window of its process; if the guess is wrong, right-click the row and pick **Next window of this terminal** until it appears, or name it directly in **Window of this terminal ▸ window N/M** (the extension lists the windows they own, so the menu is there before the first click). The board keeps that window for the session in `~/.cache/overseer/windows.json`, so a restart does not have to learn it again; a window opened or closed renumbers them, and the memory is then dropped rather than raising a stranger. The memory lives in the board, not in the Shell: a click on the board gives the board the focus, so from inside the extension the focused window is never one of the process's own and it could only re-raise the window it raised last.

### kitty

kitty is one of the terminals whose tabs Overseer can select, because kitty knows which process runs in which tab. It needs its remote control on — in `~/.config/kitty/kitty.conf`:

```conf
allow_remote_control socket-only
listen_on unix:/tmp/kitty-{kitty_pid}
```

then restart kitty. A click then runs `kitty @ --to <socket> focus-window --match id:<tab>` and raises the kitty window. Without those two lines the click only raises the window and the title bar says `needs kitty r-c`.

Start it with your session (optional): create `~/.config/autostart/overseer.desktop`, with the real path of your clone:

```ini
[Desktop Entry]
Type=Application
Name=Overseer
Exec=python3 /path/to/overseer/overseer.py
X-GNOME-Autostart-enabled=true
```

## Terminals: what a click can select

Overseer can only select the tab or pane of a terminal that publishes a way to map a process to its tab. That is a short list, so here is exactly what is covered:

| Where the session runs | What a click does | What it needs |
|---|---|---|
| tmux, in any terminal | selects the right window and pane, then raises the window | `tmux`; zellij is not wired (see [Adding your terminal](#adding-your-terminal-prs-welcome)) |
| kitty | selects the right tab, then raises the window | remote control on (see [kitty](#kitty) above) |
| herdr | selects the right pane | nothing |
| Konsole | selects the right tab, then raises the window | `gdbus` |
| GNOME Terminal | raises the window only, never the tab | run tmux inside it and the click lands on the pane |
| Any other terminal | raises the window only | a PR, see below |

This is the deliberate boundary of the project: **GNOME Terminal + tmux + kitty** are what we run and test. Everything else raises the window, which is still useful, and never claims more than it did — the title bar says `window only, no tab` when the tab was not switched.

### Adding your terminal (PRs welcome)

A terminal can be supported when it exposes two things: a variable in the session's environment that names its tab or pane (read from `/proc/<pid>/environ`), and a command or D-Bus call that selects that tab in the running instance. kitty has both (`KITTY_WINDOW_ID` + `kitty @ focus-window`); GNOME Terminal has neither, which is why it cannot be supported.

To add one, in `overseer.py`:

1. Write `focus_<terminal>(pid)` next to `focus_kitty`, returning `(pid_to_raise, status)`. `status is None` means "this session is not in that terminal, try the next one"; otherwise return a short status (`ok (… tab)`) or a failure. Never return success when only the window came up — that is the bug this table exists to prevent.
2. Keep the status under 22 characters (the title bar shows that much) and add its long sentence to `STATUS_HELP`; that is the tooltip.
3. Call it in `focus_session`, between the multiplexer checks and `focus_konsole`, and raise its window with `raise_window()` if the terminal does not raise itself.
4. Add a test class like `Kitty` or `GnomeTerminal` in `tests/test_overseer.py`, mocking the terminal's command, then run `python3 -m unittest discover -s tests`. Say in the PR which real terminal version you tested it against.

Terminals we know of and why they are not in yet: WezTerm (`wezterm cli list --format json` and `activate-pane --pane-id` exist, but no stable release since feb 2024), foot and alacritty (no tabs: tmux already covers them), GNOME Console, Ghostty and Ptyxis (tabs, but no channel to select one). If you use one of them and it does have the two pieces above, the PR is a few dozen lines.

## Desktop apps: what a click opens

A desktop app shows one window for all its sessions, so a click opens the right session only when the app has a deep link for it:

| App | What a click does | How | Click tested on |
|---|---|---|---|
| Claude desktop (Code tab) | opens the right session | `claude://code/continue?session=local_<id>` | 5.11492.5 |
| ChatGPT desktop (Codex) | opens the right thread | `codex://threads/<id>` | 26.1117.31558 |
| Hermes desktop | opens the right conversation | `hermes://open/<session id>`, handed to the running app by starting its binary again (it registers no link handler on Linux) | v0.23.5 |

All three are tested on Linux (Ubuntu 24.04). Any other app raises its window only. Your app has a deep link we do not use, or you tested on another app version or OS: a PR is welcome. Set `url=` on its row (see `codex_row`) and say in the PR which app version you tested.

## Use

```bash
python3 overseer.py           # the window
python3 overseer.py --list    # print the sessions once in the terminal, no window
python3 overseer.py --next    # focus the session to handle next, then exit
python3 overseer.py --help    # all options
```

An empty board (or an empty `--list`) means no session is running: start Claude Code, Codex, OpenCode or a Hermes CLI and its row appears within the refresh period. Servers and gateways (`hermes gateway`, `opencode serve`) are not sessions and are not listed.

### What a row shows

- Top line: session name, share of the last 30 min spent working, session age, model.
- Bottom line: folder and git branch, number of prompts, memory, context size, and a small timeline of the context over 30 min.

| Colour / sign | Meaning |
|---|---|
| grey | the agent is working |
| green → yellow → red → brown | idle since: fades green to yellow over 5 min (the prompt cache window), to red at 1 h, then towards brown-black. Steps set in the config |
| purple `?` | the agent waits for you (permission prompt, question). Click it to see what for |
| yellow `⚠` | an API error in the last 30 min. Click it to read it |

A desktop notification pops up when a session finishes or starts waiting for you (`--no-notify` turns it off).

### Mouse

- **Click a row**: the terminal tab, pane or app window of that session comes to the front. This changes the focused window, on purpose. Tabs are switched for kitty and Konsole, panes for tmux and herdr; GNOME Terminal is raised without its tab, so it says so. The full matrix is in [Terminals](#terminals-what-a-click-can-select).
- **Right-click a row**: hide that session until its process ends, or pick a theme.
- **◐ button**: next theme. Themes: dark, light, terminal, terminal-light, crt, steampunk, cga, yacht.

| steampunk | yacht |
|---|---|
| ![Overseer, steampunk theme](docs/screenshot-steampunk.png) | ![Overseer, yacht theme](docs/screenshot-yacht.png) |

### Options

| Option | Default | Effect |
|---|---|---|
| `--warn N` | config (300) | orange level after N s idle |
| `--limit N` | config (3600) | red level after N s idle |
| `--interval N` | 10 | refresh every N s |
| `--theme NAME` | last one picked | start with this theme |
| `--no-notify` | | no desktop notification |
| `--no-limits` | | hide the account limits bar |
| `--list` | | print once and exit |
| `--next` | | focus the session waiting for you, else the one closest to losing its cache. Bind it to a keyboard shortcut |
| `--focus PID` | | focus the terminal tab or app window of process PID and exit |

### Config

`~/.config/overseer/config.toml` (created with comments on first run; right-click > *Edit config…* opens it). Reloaded live.

- `[colors] steps`: `[idle minutes, colour]`, faded in between; `busy`, `waiting` (approval) colours.
- `[fields]`: turn each field on/off (model, uptime, busy, folder, branch, memory, turns, context, percent, chart); `align = "left"` or `"right"`. Columns stay aligned.
- `[hide] after`: hide idle sessions after N minutes (0 = never).

## Supported tools

| Tool | What is listed |
|---|---|
| Claude Code | CLI sessions, background sessions (shown in the console that displays them), the Code tab of the Claude desktop app |
| Codex | CLI sessions, the ChatGPT desktop app |
| OpenCode | TUI sessions |
| Hermes | CLI sessions (profile and title), the Hermes desktop app |

Config folders follow each tool's own variable when it is set in the environment that starts Overseer: `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `HERMES_HOME`, `XDG_DATA_HOME` (OpenCode). Otherwise the defaults (`~/.claude`, `~/.codex`, `~/.hermes`, `~/.local/share/opencode`).

## Limits: when it does not work

| Case | What happens |
|---|---|
| Not Linux | does not run (reads `/proc`) |
| Konsole, kitty, tmux, herdr | a click selects the right tab or pane and raises the window (see [Terminals](#terminals-what-a-click-can-select)) |
| GNOME Terminal and every other terminal | a click raises the terminal window, not the right tab: GNOME Terminal keeps every tab inside one window and exposes no page number, so nothing outside it can tell which tab holds a session. Put tmux inside it, or see [Adding your terminal](#adding-your-terminal-prs-welcome). Tools that do expose it (zellij's `focus-pane-id`, WezTerm's `activate-pane`) are not wired yet: a PR is welcome |
| Desktop apps | a click opens the right session in Claude, ChatGPT (Codex) and Hermes desktop; any other app only raises its window (see [Desktop apps](#desktop-apps-what-a-click-opens)) |
| Wayland | the board runs on XWayland to stay on top; a click raises a window through the GNOME extension (see Wayland above), `kdotool`, `swaymsg` or `hyprctl`; without one of them it says so. A Wayland session with no XWayland cannot stay above other windows |
| Sessions inside Docker or another container | ignored |
| "Waits for you" for Hermes and OpenCode | a guess from the last messages; can be wrong |
| Claude background session moved to another console | followed from internal Claude files that are not a stable format; after a Claude update the click may go to the old console |
| Tool updates | Overseer reads files the tools do not document. A new version of a tool can break a row until Overseer is updated |

## Account limits bar (optional)

The title bar can show the account limits: the 5 h window, the weekly window, and the share of the week already elapsed. Without the data, the bar is simply hidden; everything else works.

Overseer reads `~/.cache/overseer/limits.json`:

```json
{"updated": 1795100000.0, "rate_limits": {
  "five_hour": {"used_percentage": 37, "resets_at": 1795139400},
  "seven_day": {"used_percentage": 63, "resets_at": 1795345200}}}
```

Nothing writes that file by default. Each tool has to share its numbers.

### Claude Code

Claude Code only gives the limits to the status line script. Add this near the top of `~/.claude/statusline.sh`, right after the script reads stdin into `$input`:

```bash
if echo "$input" | jq -e '.rate_limits' >/dev/null 2>&1; then
  mkdir -p ~/.cache/overseer
  echo "$input" | jq -c '{updated: now, rate_limits: .rate_limits}' > ~/.cache/overseer/limits.json.tmp \
    && mv ~/.cache/overseer/limits.json.tmp ~/.cache/overseer/limits.json
fi
```

- Needs `jq`.
- Turn it off: delete those lines, or start the board with `--no-limits`.
- The file refreshes only while a Claude session redraws its status line. Percentages older than 10 min show "as of Xm ago". The elapsed share of the week comes from the clock and is always fresh.

### OpenAI / Codex

Not supported yet. Codex has no status line script to hook. It logs the limits in its session files (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`, events `token_count`, field `payload.rate_limits`), but Overseer does not read them yet.

## License

MIT, see `LICENSE`.
