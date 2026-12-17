# Overseer

A small always-on-top window that lists your running AI coding sessions (Claude Code, Codex, OpenCode, Hermes, Antigravity), shows which one is working, which one waits for you, and which one is about to lose its prompt cache. Click a row to jump to its terminal or app window.

![Overseer, dark theme](docs/screenshot-dark.png)

**Read-only for your sessions.** Overseer only reads the files and processes the tools already leave on disk. It never sends input to a session, sends no prompt and makes no network call. To find a GNOME Terminal tab it changes that tab's title for a fraction of a second, then restores it. It changes three things: the focus (a click brings another window or tab to the front), its own settings files, and, only if you pick **Close session…** and confirm, it stops that CLI session with SIGTERM. The files it writes are listed in [Files Overseer writes](#files-overseer-writes).

## Install
Python 3.10 or newer; the config file needs 3.11 (on 3.10 the defaults apply).

Linux only, with a desktop (GTK 3). Tested on Ubuntu with X11 and with GNOME 46 on Wayland. The GNOME extension declares GNOME 45 to 51; only 46 was tried, and below 45 it cannot load.
```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-atspi-2.0 xdotool x11-utils libglib2.0-bin xdg-utils libnotify-bin git
git clone https://github.com/AIverflow/overseer.git
cd overseer
python3 overseer.py
```
No pip package, no other dependency. Without one of the helper tools the board still runs: a click on a row says which package is missing.

### Wayland
- **Always on top.** A native Wayland window cannot stay above the others, so Overseer restarts itself on XWayland when it starts on Wayland. `OVERSEER_BACKEND=wayland` stays native (the board then drops behind other windows).
- **Click to focus.** Wayland lets no application raise another's window. On GNOME, install the extension in `gnome-extension/`; it raises the window from inside the Shell.
```bash
cp -r gnome-extension ~/.local/share/gnome-shell/extensions/overseer-focus@aiverflow.github.io
# log out and back in (a Shell extension cannot be loaded in a running Wayland session), then:
gnome-extensions enable overseer-focus@aiverflow.github.io
```
Without the extension a click on a native Wayland window says what to install. The extension answers on `io.github.aiverflow.OverseerFocus` (and `org.overseer.Focus` for older installs). XWayland windows (xterm, older Electron apps) are raised with `xdotool`. On KDE the click needs `kdotool`; on sway `swaymsg`; on Hyprland `hyprctl`.

When one process owns several windows, a pid does not say which to raise:
- **kitty**: the window number kitty reports for the tab is used.
- **GNOME Terminal**: the right tab is found and selected, then its window raised (no tmux needed); see [Terminals](#terminals-what-a-click-can-select).
- **VS Code** (and forks): the window titled with the session's folder, or its closest parent.
- **Anything else**: right-click the row > **Window of this terminal ▸** (or **Next window of this terminal**); the choice is kept per tab in `state.json`.

The title bar says which window came up: `ok (win 2/3)`, or `win 2/3, no tab` when its tab could not be switched.

### kitty
kitty needs its remote control on, in `~/.config/kitty/kitty.conf` (then restart kitty):
```conf
allow_remote_control socket-only
listen_on unix:/tmp/kitty-{kitty_pid}
```
Without those two lines a click only raises the window and the title bar says `needs kitty r-c`.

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
| GNOME Terminal | selects the right tab and raises its window (tab found by a temporary mark in its title, selected through the accessibility bus; works on Wayland and X11, VTE terminals only) | `gir1.2-atspi-2.0`, already on an Ubuntu desktop; tmux inside it also selects the pane |
| Any other terminal | raises the window only | a PR, see below |
This is the deliberate boundary of the project: **GNOME Terminal + tmux + kitty** are what we run and test. Everything else raises the window only and never claims more: the title bar says `window only, no tab`.

### Adding your terminal (PRs welcome)
A terminal can be supported when it exposes an environment variable naming its tab or pane (read from `/proc/<pid>/environ`) and a command or D-Bus call that selects it, as kitty does.
In `overseer.py`: write `focus_<terminal>(pid)` next to `focus_kitty` returning `(pid_to_raise, status)` (`None` = not in that terminal; never report success when only the window came up), add its status (under 22 characters) to `STATUS_HELP`, call it in `focus_session` before `focus_konsole`, add a test class, and say which terminal version you tested.
Not in yet: WezTerm (no stable release since feb 2024), zellij, foot and alacritty (no tabs: tmux covers them), GNOME Console, Ghostty and Ptyxis (no channel to select a tab).

## Desktop apps: what a click opens
A desktop app shows one window for all its sessions, so a click opens the right session only when the app has a deep link for it:
| App | What a click does | How | Click tested on |
|---|---|---|---|
| Claude desktop (Code tab) | opens the right session | `claude://code/continue?session=local_<id>` | 5.11492.5 |
| ChatGPT desktop (Codex) | opens the right thread | `codex://threads/<id>` | 26.1117.31558 |
| Hermes desktop | opens the right conversation | `hermes://open/<session id>`, handed to the running app by starting its binary again (it registers no link handler on Linux) | v0.23.5 |
| Antigravity app | raises its window | `antigravity://open` takes a prompt, not a conversation, so no per-session link yet | not tested |
The first three are tested on Linux (Ubuntu 24.04). Any other app raises its window only. A deep link we do not use, or another app version: a PR is welcome (set `url=` on its row, see `codex_row`).

## Use
```bash
python3 overseer.py           # the window
python3 overseer.py --list    # print the sessions once in the terminal, no window
python3 overseer.py --next    # focus the session to handle next, then exit
python3 overseer.py --help    # all options
```
An empty board (or an empty `--list`) means no session is running: start Claude Code, Codex, OpenCode, a Hermes CLI or Antigravity (`agy` or its app) and its row appears within the refresh period. Servers and gateways (`hermes gateway`, `opencode serve`) are not sessions and are not listed.

### What a row shows
- Left: the **timer pill** (see [Timer modes](#timer-modes)). Top line: name, share of the last 30 min spent working, uptime, **model pill**, sign. Bottom line: folder and git branch, memory, turns, context size, a timeline of the context over 30 min.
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
**Minimal mode** shows one line per session: timer, logo and name at the start; model pill and sign at the end (items set in `[minimal]`).

### Mouse
- **Click a row**: brings that session's terminal tab, pane or app window to the front; this changes the focused window, on purpose. What gets selected: see [Terminals](#terminals-what-a-click-can-select) and [Desktop apps](#desktop-apps-what-a-click-opens).
- **Right-click a row**: hide it until its process ends; **Next window of this terminal** or **Window of this terminal ▸**; **Close session…** (CLI rows only; it asks, then sends SIGTERM).
- **Right-click anywhere in the list**: **Minimal** (on/off), **Theme ▸**, **Timer ▸** (age, countdown, underline), **Edit config…**, and **Show hidden sessions** when some are hidden.
- **◐ button**: the theme menu (dark, light, terminal, terminal-light, crt, steampunk, cga, yacht). **▭ button**: minimal mode on/off.

![Overseer, steampunk theme](docs/screenshot-steampunk.png) ![Overseer, yacht theme](docs/screenshot-yacht.png)
### Options
| Option | Default | Effect |
|---|---|---|
| `--warn N` | config (300) | yellow level after N s idle |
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
`~/.config/overseer/config.toml` (created with comments on first run; right-click > *Edit config…* opens it). Reloaded live. Colours are `#rrggbb` or `#rgb`. A config error shows `config error` in the title bar. On Python 3.10 the file is ignored.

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
The timer needs the time left on each session's prompt cache, worked out from what each tool leaves on disk:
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
| Not Linux | does not run (reads `/proc`) |
| Terminals and desktop apps | what a click selects is in [Terminals](#terminals-what-a-click-can-select) and [Desktop apps](#desktop-apps-what-a-click-opens); the rest raises the window only |
| Wayland | needs the GNOME extension, `kdotool`, `swaymsg` or `hyprctl` to raise a window (see [Wayland](#wayland)). With no XWayland the board cannot stay above other windows |
| Sessions inside Docker or another container | ignored |
| "Waits for you" for Hermes and OpenCode | a guess from the last messages; can be wrong |
| Claude background session moved to another console | followed from internal Claude files; after a Claude update the click may go to the old console |
| Tool updates | Overseer reads files the tools do not document; a new tool version can break a row until Overseer is updated |
| A tool's files unreadable | that tool's rows are missing and the title bar shows `<tool>: read error` (also on stderr); the others still show |

## Account limits bar (optional)
The title bar can show the account limits: the 5 h window, the weekly window, and the share of the week already elapsed. Without the data, the bar is simply hidden; everything else works.

Overseer reads `~/.cache/overseer/limits.json`:
```json
{"updated": 1795100000.0, "rate_limits": {"five_hour": {"used_percentage": 37, "resets_at": 1795139400},
  "seven_day": {"used_percentage": 63, "resets_at": 1795345200}}}
```
Nothing writes that file by default; each tool has to share its numbers.

**Claude Code:** only gives the limits to the status line script. Add this near the top of `~/.claude/statusline.sh`, right after the script reads stdin into `$input`:
```bash
if echo "$input" | jq -e '.rate_limits' >/dev/null 2>&1; then
  mkdir -p ~/.cache/overseer
  echo "$input" | jq -c '{updated: now, rate_limits: .rate_limits}' > ~/.cache/overseer/limits.json.tmp \
    && mv ~/.cache/overseer/limits.json.tmp ~/.cache/overseer/limits.json
fi
```
Needs `jq`. Turn it off: delete those lines, or start with `--no-limits`. The file refreshes only while a Claude session redraws its status line; percentages older than 10 min show "as of Xm ago".

**OpenAI / Codex:** not supported yet (no status line script to hook; Overseer does not read the limits Codex logs in its session files).

## Files Overseer writes
| What | Where | Written by | `--uninstall` removes it |
|---|---|---|---|
| config | `~/.config/overseer/config.toml` | Overseer writes the commented template on first run; you edit it | yes, the whole folder |
| saved choices | `~/.config/overseer/state.json` | Overseer, on each click | yes, with the folder |
| cache: art | `~/.cache/overseer/art/` | Overseer, at each start (theme textures) | yes, the whole cache folder |
| cache: limits | `~/.cache/overseer/limits.json` | your status line script (see [Account limits bar](#account-limits-bar-optional)) | yes, with the cache folder |
| autostart | `~/.config/autostart/overseer.desktop` | you, from the README | only if its `Exec=` line runs `overseer.py` |
| GNOME focus extension | `~/.local/share/gnome-shell/extensions/overseer-focus@aiverflow.github.io/` (`overseer-focus@theo/` for installs made before the rename) | you, from the README | yes, after disabling it |
| status line lines | `~/.claude/statusline.sh` | you, from the README | no: it prints a hint |
| the clone | the folder with `overseer.py` | you | no: it prints the path |
If `OVERSEER_CONFIG` is set to a config file, its folder is the config folder. If that folder is not named `overseer`, `--uninstall` removes only `config.toml` and `state.json` in it.

**Remove everything:**
```bash
python3 overseer.py --uninstall        # lists what exists, asks first
python3 overseer.py --uninstall --yes  # no question
```
Close Overseer first; remove the status line lines and the clone yourself, as the hints say.

## License
MIT, see `LICENSE`.
