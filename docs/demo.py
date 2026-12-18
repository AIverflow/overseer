#!/usr/bin/env python3
"""Overseer on fake sessions, for the README screenshots.

    python3 docs/demo.py                      # the board, dark theme, made-up rows
    python3 docs/demo.py --theme yacht --minimal
    GDK_SCALE=2 python3 docs/demo.py --shot docs/screenshot-dark.png   # save the window as PNG and quit
    xvfb-run -a -s "-screen 0 3000x2400x24" env GDK_SCALE=2 python3 docs/demo.py --shot x.png  # off your screen

Nothing of this machine shows: the rows, branches, memory and limits bar are made up here, and the
board's config and saved choices live in a temporary folder. Dev tool only, not part of the board.
"""
import argparse
import os
import random
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["OVERSEER_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="overseer-demo-"), "config.toml")
sys.path.insert(0, os.path.dirname(HERE))
import overseer  # (after OVERSEER_CONFIG: the module reads it on import)

HOME = overseer.HOME
M = 60

# Only Codex reports its context window, so only Codex rows show "88k/272k (32%)"; the others show "142k ctx".
# kind, model, provider, title, folder, branch, state, idle age (s), up (s), turns, ctx, window, MB
SESSIONS = [
    ("claude", "claude-opus-5-5", "anthropic", "Fix the checkout test that only fails on Fridays",
     "work/shop-api", "fix/friday-flake*", "busy", 0, 95 * M, 23, 142_000, None, 412),
    ("codex", "gpt-5.5-codex", "openai", "Move the cron jobs off the server under Dave's desk",
     "work/infra", "chore/evict-dave", "idle", 70, 43 * M, 11, 88_000, 272_000, 233),
    ("opencode", "deepseek-v4", "deepseek", "Rename utils_final_v3_REAL.py to something a human would pick",
     "work/legacy-billing", "refactor/names*", "busy", 0, 65 * M, 9, 61_000, None, 96),
    ("hermes", "kimi-k3", "openrouter", "dev · Find out why staging cost $4,000 this month",
     "work/cloud-costs", "main", "wait:terminal: kubectl delete namespace staging", 2 * M + 10, 151 * M, 31,
     177_000, None, 351),
    ("claude", "claude-sonnet-5-5", "anthropic", "Add a dark mode to the dark mode toggle",
     "work/design-system", "feat/darker", "error:529 overloaded, retried 3 times", 9 * M, 25 * M, 6, 39_000, None, 188),
    ("hermes-desktop", "gemini-3-pro", "google", "dev · Write the postmortem for the coffee machine outage",
     "notes/incidents", "", "idle", 24 * M, 70 * M, 8, 52_000, None, 0),
    ("codex", "gpt-5.5", "openai", "Teach CI to stop emailing the CEO on every typo",
     "work/ci-config", "fix/quiet-ci", "idle", 48 * M, 110 * M, 14, 64_000, 272_000, 205),
    ("claude-desktop", "claude-haiku-5-5", "anthropic", "Delete 40k lines of dead code (carefully)",
     "work/monolith", "cleanup/the-purge*", "idle", 2 * 3600 + 5 * M, 250 * M, 4, 24_000, None, 0),
]


def fake_rows(now):
    rows, branches = [], {}
    for i, (kind, model, prov, title, folder, branch, state, idle, up, turns, ctx, window, mb) in enumerate(SESSIONS):
        cwd = os.path.join(HOME, folder)
        busy = state == "busy"
        r = overseer.Row(kind, title, cwd, 41200 + 37 * i, busy, now - idle, model=model, provider=prov,
                         ctx=ctx, window=window, started=now - up, turns=turns,
                         waiting=state[5:] if state.startswith("wait:") else "",
                         error=(now - idle - 30, state[6:]) if state.startswith("error:") else None)
        if kind.startswith("claude") and not busy:
            r.cache_until = now - idle + 60 * M if kind == "claude" else now - idle + 5 * M  # 1 h vs 5 min cache
        r.mb = mb
        branches[cwd] = branch
        rows.append(r)
    rows.sort(key=lambda r: (not r.busy, not r.waiting, r.age))
    return rows, branches


def seed_history(rows, now):
    """30 min of samples, as if the board had been open: busy share and timeline on every row.

    Real sessions work in bursts: a few busy samples (tool calls, a big file read now and then), then a pause
    while the user reads or types. Random but seeded, so every run draws the same board."""
    step = overseer.SPARK_SECS / overseer.SPARK_BARS
    for n, r in enumerate(rows):
        rng = random.Random(n * 7919 + 13)
        times = [now - overseer.SPARK_SECS + k * step for k in range(overseer.SPARK_BARS)]
        active, on, left = [], rng.random() < 0.5, rng.randint(1, 6)
        for t in times:
            if left == 0:
                on, left = not on, rng.randint(1, 7) if not on else rng.randint(2, 12)
            left -= 1
            active.append((on or (r.busy and t > now - 3 * step)) and t < r.since + (step if r.busy else 0))
        grow = [rng.lognormvariate(0, 1.0) * (6 if rng.random() < 0.08 else 1) if a else 0 for a in active]
        unit = r.ctx * 0.45 / max(1e-9, sum(grow))  # the last sample lands on r.ctx: no jump at the first refresh
        ctx, h = r.ctx * (0.55 if sum(grow) else 1), overseer.HISTORY.setdefault(tuple(overseer.row_key(r)), [])
        for t, a, g in zip(times, active, grow):
            ctx += g * unit
            h.append((t, int(ctx), a))


def main():
    ap = argparse.ArgumentParser(description="Overseer on fake sessions (README screenshots)")
    ap.add_argument("--theme", default="dark", choices=list(overseer.THEMES))
    ap.add_argument("--minimal", action="store_true", help="one line per session")
    ap.add_argument("--zoom", type=float, default=1.0)
    ap.add_argument("--width", type=int, default=660, help="window width before zoom (the board's own: 540)")
    ap.add_argument("--mini-width", type=int, default=520, help="the same in minimal mode (the board's own: 300)")
    ap.add_argument("--shot", metavar="PNG", help="save the window as a PNG after it is drawn, then quit")
    ap.add_argument("--gtk-theme", help="with --shot: GTK theme (your desktop's, under xvfb-run)")
    ap.add_argument("--icon-theme", help="with --shot: icon theme (your desktop's, under xvfb-run)")
    a = ap.parse_args()

    now = time.time()
    rows, branches = fake_rows(now)
    overseer.FULL_W, overseer.MINI_W = a.width, a.mini_width  # a little wider than the default: titles read in full
    overseer.all_rows = lambda: rows
    overseer.git_branch = lambda cwd, now=None: branches.get(cwd, "")
    overseer.rss_mb = lambda pid: next((r.mb or None for r in rows if r.pid == pid), None)
    overseer.fmt_limits = lambda now=None: "5h 42% · week 61% · 57% of the week gone"
    for key, value in (("theme", a.theme), ("minimal", a.minimal), ("zoom", a.zoom)):
        overseer.save_state(key, value)
    seed_history(rows, now)

    if a.shot:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        from gi.repository import GLib, Gtk

        # A virtual display has no desktop settings: take the desktop's look so the shot matches the real board.
        settings = Gtk.Settings.get_default()
        for prop, value in (("gtk-theme-name", a.gtk_theme), ("gtk-icon-theme-name", a.icon_theme)):
            if value:
                settings.set_property(prop, value)
        def unhover(w):
            """No row lit by the mouse: the pointer happens to sit over the window when it opens."""
            w.unset_state_flags(Gtk.StateFlags.PRELIGHT)
            if isinstance(w, Gtk.Container):
                w.forall(unhover)

        def shoot():
            wins = [w for w in Gtk.Window.list_toplevels() if w.get_visible() and w.get_window()]
            if not wins:
                return True  # not mapped yet
            unhover(wins[0])
            while Gtk.events_pending():
                Gtk.main_iteration()
            # Drawn into an image, not read off the screen: a panel, another window or the screen edge
            # over the board cannot spoil the shot.
            import cairo
            win, scale = wins[0], wins[0].get_scale_factor()
            # Only the board: the window's few pixels of shadow margin around it are left out.
            top, body = win.get_titlebar().get_allocation(), win.get_child().get_allocation()
            x0, y0 = min(top.x, body.x), min(top.y, body.y)
            w, h = max(top.x + top.width, body.x + body.width) - x0, body.y + body.height - y0
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w * scale, h * scale)
            cr = cairo.Context(surface)
            cr.scale(scale, scale)
            cr.translate(-x0, -y0)
            win.draw(cr)
            # The board ends 2 px under its last row; give it the same air as the sides, in its own colour.
            pad = 6
            data, stride = surface.get_data(), surface.get_stride()
            b, g, r_ = data[(h * scale - 1) * stride], data[(h * scale - 1) * stride + 1], data[(h * scale - 1) * stride + 2]
            out = cairo.ImageSurface(cairo.FORMAT_ARGB32, w * scale, (h + pad) * scale)
            ocr = cairo.Context(out)
            ocr.set_source_rgb(r_ / 255, g / 255, b / 255)
            ocr.paint()
            ocr.set_source_surface(surface, 0, 0)
            ocr.paint()
            surface, h = out, h + pad
            surface.write_to_png(a.shot)
            print(f"{a.shot}: {w * scale}x{h * scale}")
            Gtk.main_quit()
            return False

        GLib.timeout_add(2500, shoot)

    sys.argv = [sys.argv[0], "--no-notify", "--theme", a.theme, "--interval", "3600"]
    overseer.main()


if __name__ == "__main__":
    main()
