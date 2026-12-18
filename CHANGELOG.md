# Changelog

What changed for people who use Overseer. The format follows [Keep a Changelog](https://keepachangelog.com/).

## 0.2.0 — 2026-12-18

### Added

- **Wayland.** The board stays on top on Wayland, and a click raises the right window: through a small GNOME extension (GNOME 45 to 51), or `kdotool` on KDE, `swaymsg` on sway, `hyprctl` on Hyprland.
- **GNOME Terminal and kitty.** A click selects the session's tab and raises its window, without tmux; GNOME Terminal on X11 and Wayland, kitty with its remote control on.
- **Antigravity.** Its CLI sessions (`agy`) and its desktop app are listed.
- **Desktop apps.** A click opens the right session in the Claude desktop app (Code tab) and the right conversation in the Hermes desktop app.
- **Terminals with several windows.** VS Code windows are told apart by their folder; for other terminals, right-click a row to name the window that holds it, and the choice is kept.
- **Minimal mode.** One line per session (the ▭ button), with the items picked in `[minimal]`.
- **Timer modes.** Idle age, prompt cache countdown or cache underline, from the right-click menu.
- **Config file.** `~/.config/overseer/config.toml`: colour steps, fields shown, hiding idle sessions, prompt cache rules; reloaded live. A mistake shows `config error` in the title bar.
- **Zoom.** Ctrl+wheel or Ctrl +/-/0, remembered.
- **Right-click.** Close a CLI session (it asks first).
- **Provider.** The model pill names who bills it: `anth opus-5-5`, `or kimi-k3`.
- **Themes.** `terminal-light`; every theme shows the session name at the same size.
- **Icon.** Overseer has its own icon in the taskbar and Alt-Tab (`overseer.svg`).
- `--uninstall` lists every file Overseer put on the machine and removes it; `--version`.

### Changed

- Timers show minutes, not seconds: `<1m`, `4m`, `1h05m`.
- `--next` picks the session waiting for you, else the one closest to losing its prompt cache.
- `--list` is shorter: no empty columns. On desktop app rows, the memory says `app`: it is the whole app's.
- Every choice made by clicking (theme, timer, minimal, hidden sessions, windows) is kept in one `state.json` next to the config.
- The window has no dark frame any more and shrinks to its rows.
- README rewritten: supported tools first, a guide after the install, GNOME and Wayland in one place, new screenshots.

### Fixed

- Claude Code sessions no longer stay stuck on "busy" after a turn ends; the idle age counts from the last reply.
- Hermes CLI sessions are matched to the right terminal, including after `/new` and when several CLIs start together.
- One tool whose files cannot be read no longer freezes the whole board: its rows are missing and the title bar says `<tool>: read error`.
- A colour name in the config (`"red"`) no longer empties the board.
- On Python 3.10 the config file is ignored, and Overseer now says so.
- `--uninstall` finds the GNOME extension under its current name.
- A double click counts as one click.

## 0.1.0 — 2026-11-20

First public version: an always-on-top board of the running Claude Code, Codex, OpenCode and Hermes sessions, with busy, waiting and idle states, and a click that brings up the session's tmux or herdr pane, Konsole tab, or app window.
