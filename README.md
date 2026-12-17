# Overseer

A small always-on-top window that lists your running AI coding sessions (Claude Code, Codex, OpenCode, Hermes, Antigravity), shows which one is working, which one waits for you, and which one is about to lose its prompt cache. Click a row to jump to its terminal or app window.

![Overseer, dark theme](docs/screenshot-dark.png)

**Read-only for your sessions.** Overseer only reads the files and processes the tools already leave on disk. It never writes to a session, sends no prompt and makes no network call. It changes three things: the focus (a click brings another window or tab to the front), its own settings files, and, only if you pick **Close session…** and confirm, it stops that CLI session with SIGTERM. The files it writes are listed in [Files Overseer writes](#files-overseer-writes).

## Install

Linux only, with a desktop (GTK 3). Tested on Ubuntu with X11 and with GNOME 46 on Wayland. The GNOME extension declares GNOME 45 to 51: it uses only the window list and window activation, which have not changed across them, but only 46 was tried. Below 45 it cannot load (its imports need 45).

```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-atspi-2.0 xdotool x11-utils libglib2.0-bin xdg-utils libnotify-bin git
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
cp -r gnome-extension ~/.local/share/gnome-shell/extensions/overseer-focus@aiverflow.github.io
# log out and back in (a Shell extension cannot be loaded in a running Wayland session), then:
gnome-extensions enable overseer-focus@aiverflow.github.io
```

Without the extension the board still works; a click on a session that runs in a native Wayland window says what to install. The extension answers on `io.github.aiverflow.OverseerFocus` and, for a board installed before that name, on `org.overseer.Focus`. Only processes of your own session user can reach the session bus, and those can raise their own windows anyway. Windows that run on XWayland (xterm, older Electron apps) are raised with `xdotool` and need nothing more; native Wayland windows (GNOME Terminal, recent VS Code and Electron apps) go through the extension. On KDE the click needs `kdotool`; on sway `swaymsg` and on Hyprland `hyprctl`, both already installed.

When one process owns several windows — every GNOME Terminal window, every VS Code window, and all the OS windows of a single-instance kitty — a pid alone does not say which window to raise. Overseer finds it this way:

- **kitty** numbers its OS windows in creation order and says which one holds the tab: Overseer passes that number on.
- **GNOME Terminal** says nothing, so Overseer asks the terminal itself: it saves the title of the session's tab on the terminal's title stack, writes a unique mark in its place, raises the one window whose title bears the mark, and restores the title — you see nothing. A window carries the title of the tab it shows, so this finds the window of a session in the front tab of its window. A tab behind another one lends its window no title, but its own tab label carries the mark: Overseer selects that tab through the accessibility bus (AT-SPI, on in every GNOME session), as a click on it would, and the window then bears the mark. So a click switches GNOME Terminal to the right tab, and raises the right window, with no tmux needed. It works on Wayland (through the extension) and on X11 (through `xdotool`). Only terminals built on VTE, which keep a title stack, are marked; GNOME Terminal is the one tested.
- **VS Code** (and its forks) titles each window after the folder it opened: the window naming the session's folder, or its closest parent, is raised.
- **Anything else, or a tab neither the title nor the accessibility bus could find**: Overseer raises the window you named by right-clicking the row, **Window of this terminal ▸ window N/M** (or **Next window of this terminal**). The choice is kept per terminal tab, so every pane of one tmux session follows it, in `state.json` (next to the config), so a restart does not have to learn it again; a window opened or closed renumbers them, and the memory is then dropped rather than raising a stranger. Before anything is named, the click guesses from the order the tabs were opened.

The title bar says which window came up: `ok (win 2/3)`, or `win 2/3, no tab` when the window came up but its tab could not be switched.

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
| GNOME Terminal | selects the right tab (found by a mark in its title, selected through the accessibility bus) and raises its window | `gir1.2-atspi-2.0`, already on an Ubuntu desktop; tmux inside it also selects the pane |
| Any other terminal | raises the window only | a PR, see below |

This is the deliberate boundary of the project: **GNOME Terminal + tmux + kitty** are what we run and test. Everything else raises the window, which is still useful, and never claims more than it did — the title bar says `window only, no tab` when the tab was not switched.

### Adding your terminal (PRs welcome)

A terminal can be supported when it exposes two things: a variable in the session's environment that names its tab or pane (read from `/proc/<pid>/environ`), and a command or D-Bus call that selects that tab in the running instance. kitty has both (`KITTY_WINDOW_ID` + `kitty @ focus-window`); GNOME Terminal has neither, and is reached another way: its tab is found by a mark in its title and selected through the accessibility bus (see [Wayland](#wayland)).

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
| Antigravity app | raises its window | `antigravity://open` takes a prompt, not a conversation, so no per-session link yet | not tested |

The first three are tested on Linux (Ubuntu 24.04). Any other app raises its window only. Your app has a deep link we do not use, or you tested on another app version or OS: a PR is welcome. Set `url=` on its row (see `codex_row`) and say in the PR which app version you tested.

## Use

```bash
python3 overseer.py           # the window
python3 overseer.py --list    # print the sessions once in the terminal, no window
python3 overseer.py --next    # focus the session to handle next, then exit
python3 overseer.py --help    # all options
```

An empty board (or an empty `--list`) means no session is running: start Claude Code, Codex, OpenCode, a Hermes CLI or Antigravity (`agy` or its app) and its row appears within the refresh period. Servers and gateways (`hermes gateway`, `opencode serve`) are not sessions and are not listed.

### What a row shows

- Left: the **timer pill** (see [Timer modes](#timer-modes)).
- Top line: session name, share of the last 30 min spent working, uptime, the **model pill** and the sign.
- Bottom line: folder and git branch, memory, turns, context size, and a small timeline of the context over 30 min.
- The model pill shows the provider first, short: `anth opus-5-5`. Short names: `anth` (Anthropic, always for Claude Code rows), `oai`, `or`, `deep`, `goog`; any other provider, its first 4 letters. Turn it off with `[fields] provider = false`.
- Times have no seconds: `<1m`, `4m`, `1h05m`.

| Colour / sign | Meaning |
|---|---|
| blue (`[colors] busy`) | the agent is working (the pill says `busy`) |
| green → yellow → red → brown | idle time: fades green to yellow at 5 min (the prompt cache window), to red at 1 h, then towards brown-black. Steps set in `[colors]` |
| purple `?` | the agent waits for you (permission prompt, question). Click it to see what for. The pill turns purple too |
| yellow `⚠` | an API error in the last 30 min. Click it to read it |

A desktop notification pops up when a session finishes or starts waiting for you (`--no-notify` turns it off).

### Timer modes

The timer pill has three modes. Pick one with right-click > **Timer**; the choice is kept in `state.json`.

| Mode | The pill shows | Colour |
|---|---|---|
| `age` (default) | idle time, e.g. `4m` | the idle colours above |
| `countdown` | cache time left: `● 12m` | by time left, `[timer] countdown_steps`: red, yellow, green |
| `underline` | idle time, with a line under it that empties as the cache runs out | the line uses the countdown colours |

| Sign | Meaning |
|---|---|
| `○` before the time | the prompt cache is cold. In countdown mode: `○ -3m` = cold for 3 min |
| `●` before the time | the cache is warm (countdown mode) |
| italic time (countdown mode) | cache lifetime unknown: no data for this session (for example local models). The tooltip says so |

### Minimal mode

One line per session: timer, logo and name at the start; model pill and sign at the end. The items are set in `[minimal]`. Toggle with the **▭** button or right-click > **Minimal**.

### Mouse

- **Click a row**: the terminal tab, pane or app window of that session comes to the front. This changes the focused window, on purpose. Tabs are switched for kitty and Konsole, panes for tmux and herdr; GNOME Terminal is raised without its tab, so it says so. The full matrix is in [Terminals](#terminals-what-a-click-can-select).
- **Right-click a row**: hide it until its process ends; **Next window of this terminal** or **Window of this terminal ▸**; **Close session…** (CLI rows only; it asks, then sends SIGTERM).
- **Right-click anywhere in the list**: **Minimal** (on/off), **Theme ▸**, **Timer ▸** (age, countdown, underline), **Edit config…**, and **Show hidden sessions** when some are hidden.
- **◐ button**: the theme menu. Themes: dark, light, terminal, terminal-light, crt, steampunk, cga, yacht.
- **▭ button**: minimal mode on/off (same as right-click > Minimal).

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
| `--uninstall` | | list every file Overseer put on this machine, ask, then remove them. See [Files Overseer writes](#files-overseer-writes) |
| `--yes` | | with `--uninstall`: do not ask |
| `--help` | | show all options |

### Config

`~/.config/overseer/config.toml` (created with comments on first run; right-click > *Edit config…* opens it). Reloaded live.

**Rule:** `config.toml` = what you type (colours, fields, rules). `state.json`, next to it = what you pick by clicking (theme, timer mode, minimal, hidden sessions, terminal windows). No setting is in both files.

| Section | What it sets |
|---|---|
| `[colors]` | `steps`: `[idle minutes, colour]`, faded in between; `busy`, `waiting` (approval) colours |
| `[fields]` | turn each field on/off: `provider` (in the model pill), model, uptime, busy, folder, branch, memory, turns, context, percent, chart. `align = "left"` or `"right"`. Columns stay aligned |
| `[hide]` | `after`: hide idle sessions after N minutes (0 = never) |
| `[minimal]` | the items of one line in minimal mode: `timer`, `logo`, `name`, `provider`, `model`, `sign` |
| `[cache]` | `[[cache.rules]]`: the prompt-cache lifetime per model (see [Prompt cache](#prompt-cache)) |
| `[timer]` | `countdown_steps`: `[minutes of cache left, colour]` for the countdown and underline modes |

## Prompt cache

The timer needs the time left on each session's prompt cache. Overseer does not ask the tool. It works it out from what each tool leaves on disk:

| Tool | Where the time left comes from | Kind |
|---|---|---|
| Hermes (CLI and desktop) | Hermes's own prompt-cache clock in its session database | read |
| Claude Code | the cache tier in the transcript (1 h or 5 min) counted from the last reply | read |
| Codex | 30 min after the last reply | assumed |
| OpenCode | 5 min after the last reply for Claude models, 30 min for others | assumed |
| no data | the pill shows the idle time in italic (countdown mode) | unknown |

**Rules override it.** A `[[cache.rules]]` block in `config.toml` sets the lifetime of the matching sessions. First match wins. `ttl` is in minutes, counted from the last reply. `model` is a regex on the model id; `provider` (optional) is a regex on the provider id (`anthropic`, `deepseek`...).

```toml
[[cache.rules]]
model = "deepseek"
provider = "^deepseek$"
ttl = 240   # minutes (example value)
```

## Supported tools

| Tool | What is listed |
|---|---|
| Claude Code | CLI sessions, background sessions (shown in the console that displays them), the Code tab of the Claude desktop app |
| Codex | CLI sessions, the ChatGPT desktop app |
| OpenCode | TUI sessions |
| Hermes | CLI sessions (profile and title), the Hermes desktop app |
| Antigravity | CLI sessions (`agy`), the Antigravity desktop app |

Config folders follow each tool's own variable when it is set in the environment that starts Overseer: `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `HERMES_HOME`, `XDG_DATA_HOME` (OpenCode), `ANTIGRAVITY_HOME` (Antigravity). Otherwise the defaults (`~/.claude`, `~/.codex`, `~/.hermes`, `~/.local/share/opencode`, `~/.gemini`).

## Limits: when it does not work

| Case | What happens |
|---|---|
| Not Linux | does not run (reads `/proc`) |
| Konsole, kitty, tmux, herdr | a click selects the right tab or pane and raises the window (see [Terminals](#terminals-what-a-click-can-select)) |
| GNOME Terminal | a click selects the right tab and raises its window, through a mark in the tab's title and the accessibility bus. Without the accessibility bus, a tab behind another one is not switched, and its window is the one you named (see [Wayland](#wayland)) |
| Every other terminal | a click raises the terminal window, not the right tab. Put tmux inside it, or see [Adding your terminal](#adding-your-terminal-prs-welcome). Tools that do expose it (zellij's `focus-pane-id`, WezTerm's `activate-pane`) are not wired yet: a PR is welcome |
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

## Files Overseer writes

| What | Where | Written by | `--uninstall` removes it |
|---|---|---|---|
| config | `~/.config/overseer/config.toml` | Overseer writes the commented template on first run; you edit it | yes, the whole folder |
| saved choices | `~/.config/overseer/state.json` | Overseer, on each click | yes, with the folder |
| cache: art | `~/.cache/overseer/art/` | Overseer, at each start (theme textures) | yes, the whole cache folder |
| cache: limits | `~/.cache/overseer/limits.json` | your status line script (see [Account limits bar](#account-limits-bar-optional)) | yes, with the cache folder |
| autostart | `~/.config/autostart/overseer.desktop` | you, from the README | only if its `Exec=` line runs `overseer.py` |
| GNOME focus extension | `~/.local/share/gnome-shell/extensions/overseer-focus@theo/` | you, from the README | yes, after disabling it |
| status line lines | `~/.claude/statusline.sh` | you, from the README | no: it prints a hint |
| the clone | the folder with `overseer.py` | you | no: it prints the path |

If `OVERSEER_CONFIG` is set to a config file, its folder is the config folder. If that folder is not named `overseer`, `--uninstall` removes only `config.toml` and `state.json` in it.

### Remove everything

```bash
python3 overseer.py --uninstall        # lists what exists, asks first
python3 overseer.py --uninstall --yes  # no question
```

Close Overseer first. Then remove the status line lines and the clone folder yourself, as the hints say.

## License

MIT, see `LICENSE`.
