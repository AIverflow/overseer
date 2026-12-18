#!/usr/bin/env python3
"""Overseer: always-on-top list of live AI coding sessions (Claude Code, Codex, OpenCode, Hermes, Antigravity — CLI and desktop apps).

Row: top = name, busy share (last 30 min), session age, model; bottom = folder + git branch, turns,
memory, context size, and a timeline of the context produced over 30 min.
Age colour: fades through the steps in ~/.config/overseer/config.toml (green, yellow at 5 min, red at 1 h,
brown-black later); blue while busy. The config also picks the fields shown and hides dead sessions.
A yellow ⚠ (error in the last 30 min) or purple ? (waiting for you) opens a detail line when clicked.
Click a row to focus its terminal (tmux, kitty, Konsole, herdr, GNOME Terminal) or app window.
On Wayland the board re-execs itself on XWayland to stay on top, and a click raises the window through
gnome-extension/ (or kdotool, swaymsg, hyprctl). A terminal that owns several windows (GNOME Terminal) is
asked which one shows the session: its tab's title is marked for an instant, a tab behind another one is
selected through the accessibility bus, and the window bearing the mark is raised. When nothing bears
it, the window named from the menu is used, kept per tab in state.json next to the config (with the
theme and hidden sessions).

  ./overseer.py          GUI
  ./overseer.py --list   print once to stdout (no GUI)

Themes: dark (default), light, terminal, terminal-light, crt, steampunk, cga, yacht.
Switch live with the ◐ button or right-click > Theme; --theme NAME starts with it.

Account limits bar: see README.
"""
import argparse
import glob
import itertools
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from datetime import datetime
from xml.sax.saxutils import escape

from themes import (
    CSS,
    MINIMAL_CSS,
    THEMES,
    age_css,
    heat,
    heat_percents,
    write_art,
)

HOME = os.path.expanduser("~")
__version__ = "0.2.0"
ICON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "overseer.svg")  # window / taskbar icon
# Data dirs of the watched tools: the tool's env variable if set, else its default. The overseer reads ITS OWN
# environment, so it only follows a variable that is set in the session that launched it (not one set in a
# tool's own session).
CLAUDE_DIR = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or f"{HOME}/.claude")
CODEX = os.path.expanduser(os.environ.get("CODEX_HOME") or f"{HOME}/.codex")
HERMES_DIR = os.path.expanduser(os.environ.get("HERMES_HOME") or f"{HOME}/.hermes")
OPENCODE_DIR = os.path.join(os.path.expanduser(os.environ.get("XDG_DATA_HOME") or f"{HOME}/.local/share"), "opencode")
ANTIGRAVITY = os.path.expanduser(os.environ.get("ANTIGRAVITY_HOME") or f"{HOME}/.gemini")
CLK = os.sysconf("SC_CLK_TCK")


# ---------------------------------------------------------------- /proc helpers
def proc_stat(pid):
    """(ppid, tty_nr, starttime_ticks) or None if the process is gone."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            data = f.read()
    except OSError:
        return None
    rest = data[data.rindex(")") + 2:].split()
    return int(rest[1]), int(rest[4]), int(rest[19])


_BOOT = []  # the boot time, read once


def boot_epoch():
    """When the machine booted, from the kernel's `btime`, read once: the same number on every call."""
    if not _BOOT:
        try:
            with open("/proc/stat") as f:
                _BOOT.append(next(int(line.split()[1]) for line in f if line.startswith("btime ")))
        except (OSError, StopIteration, ValueError, IndexError):
            with open("/proc/uptime") as f:
                _BOOT.append(time.time() - float(f.read().split()[0]))
    return _BOOT[0]


def proc_start_epoch(pid):
    """When `pid` started. It must not move: a session with nothing else to date it (a CLI with no chat
    yet) carries it in its row key. `time.time() - uptime` drifted a few milliseconds a refresh, the key
    changed every time, and the window the user had named for that row was forgotten at once."""
    st = proc_stat(pid)
    if not st:
        return None
    return boot_epoch() + st[2] / CLK


def proc_table():
    """{pid: (ppid, tty_nr, starttime_ticks, comm, cmdline bytes)} for every process: one pass over /proc."""
    table = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as f:
                data = f.read()
            rest = data[data.rindex(")") + 2:].split()
            comm = data[data.index("(") + 1:data.rindex(")")]
            try:
                with open(f"/proc/{name}/cmdline", "rb") as f:
                    cmd = f.read()
            except OSError:
                cmd = b""
            table[int(name)] = (int(rest[1]), int(rest[4]), int(rest[19]), comm, cmd)
        except (OSError, ValueError, IndexError):
            continue
    return table


_PROCS = None  # the table of the collection in progress (None outside one)


def procs():
    """The process table of the running collection, or a fresh one when called outside a collection."""
    return _PROCS if _PROCS is not None else proc_table()


def collecting():
    """Context manager: one process table for everything a collection lists, dropped when it ends."""
    class Scope:
        def __enter__(self):
            global _PROCS
            _PROCS = proc_table()

        def __exit__(self, *exc):
            global _PROCS
            _PROCS = None
    return Scope()


class Row:
    def __init__(self, kind, name, cwd, pid, busy, since, note="", model="",
                 ctx=None, window=None, started=None, waiting="", turns=None, error=None, focus_pid=None,
                 url=None, provider=""):
        self.kind, self.name, self.cwd, self.pid = kind, name, cwd, pid
        self.provider = provider  # who bills the model: openrouter, anthropic... ("" = not known)
        self.busy, self.since, self.note = busy, since, note
        self.ctx, self.window, self.started = ctx, window, started  # context tokens, max, epoch
        self.bg_short = None  # background Claude session: first 8 chars of its id
        self.focus_pid = focus_pid  # process whose terminal to focus when it differs from pid (background sessions)
        self.detached = False  # background Claude session no terminal shows: nothing to focus
        self.url = url  # deep link that opens exactly this session in its desktop app
        self.error = error  # (epoch, short text) of the last API error seen, None if none
        self.turns = turns  # number of prompts the user sent in the session
        self.waiting = waiting  # what the agent waits for from the user ("" = not waiting)
        self.model = model.rsplit("/", 1)[-1].removeprefix("claude-")  # short form
        self.cache_until = None  # epoch the prompt cache goes cold, None = unknown
        self.cache_source = ""  # "hermes", "proven", "assumed" or "rule"
        self.cache_at = None  # epoch of the last model request (a [[cache.rules]] ttl counts from it)

    @property
    def age(self):
        return max(0, time.time() - self.since)


# ---------------------------------------------------------------- Claude
def claude_transcript(session_id):
    """(model, context tokens, prompts, last error, epoch the last turn ended, epoch of the last reply,
    (cache_until, last reply) or None) of a session ("", None, None, None, None, None, None)."""
    for path in glob.glob(f"{CLAUDE_DIR}/projects/*/{session_id}.jsonl"):
        try:
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - 256_000))
                tail = f.read().decode(errors="replace")
        except OSError:
            continue
        models = [m for m in re.findall(r'"model":"([^"]+)"', tail) if m != "<synthetic>"]
        ctx = None
        for u in reversed(re.findall(r'"usage":\{([^{}]*)', tail)):  # prompt = input + cache r/w
            n = sum(int(v) for v in re.findall(
                r'"(?:input_tokens|cache_creation_input_tokens|cache_read_input_tokens)":(\d+)', u))
            if n:
                ctx = n
                break
        if models or ctx:
            return ((models[-1] if models else ""), ctx, count_lines(path, b'"type":"user"', claude_prompt),
                    claude_error(tail), claude_turn_end(tail), claude_last_reply(tail), claude_cache(tail))
    return "", None, None, None, None, None, None


def claude_cache(tail):
    """(cache_until, last reply epoch) from a transcript tail, else None. A read restarts the TTL, so the
    deadline is the last main-thread reply + the tier (1 h or 5 min) of the latest cache write that shows it."""
    last, tier = None, None
    for line in reversed(tail.splitlines()):
        if '"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
            if d.get("type") != "assistant" or d.get("isSidechain") or d["message"].get("model") == "<synthetic>":
                continue
            if last is None:
                last = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
            cc = (d["message"].get("usage") or {}).get("cache_creation") or {}
            if int(cc.get("ephemeral_1h_input_tokens") or 0) > 0:
                tier = 3600
            elif int(cc.get("ephemeral_5m_input_tokens") or 0) > 0:
                tier = 300
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if tier:
            return last + tier, last
    return None


def claude_last_reply(tail):
    """Epoch of the last model reply on the main thread in a transcript tail, else None."""
    for line in reversed(tail.splitlines()):
        if '"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
            if d.get("type") != "assistant" or d.get("isSidechain") or d["message"].get("model") == "<synthetic>":
                continue
            return datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def claude_turn_end(tail):
    """Epoch of the end of the last turn in a transcript tail, when that end is the very last event written
    (a "turn_duration" or "away_summary" line on the main thread), else None."""
    for line in reversed(tail.splitlines()):
        try:
            d = json.loads(line)
        except ValueError:  # the last line is often half-written: read the one before
            continue
        if d.get("type") == "data-flow-records":  # side-channel telemetry, never a session event
            continue
        if d.get("type") != "system" or d.get("subtype") not in ("turn_duration", "away_summary"):
            return None
        try:
            return datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, TypeError):
            return None
    return None


_TRANSCRIPT_START = {}  # session id -> epoch of its first transcript line (never changes, so cached)


def claude_session_start(session_id):
    """Epoch a Claude session really began, or None. The pid file keeps the *process* start: a /clear or a new
    session in the same CLI changes the session id but not that date, so the age would stay old."""
    if session_id in _TRANSCRIPT_START:
        return _TRANSCRIPT_START[session_id]
    start = None
    for path in glob.glob(f"{CLAUDE_DIR}/projects/*/{session_id}.jsonl"):
        try:
            with open(path, "rb") as f:
                m = re.search(rb'"timestamp":"([^"]+)"', f.read(65536))
            start = (datetime.fromisoformat(m.group(1).decode()).timestamp() if m else os.path.getmtime(path))
        except (OSError, ValueError):
            continue
        break
    if start is not None:  # a missing transcript may just not be written yet: try again next refresh
        _TRANSCRIPT_START[session_id] = start
    return start


_COUNTS = {}  # (path, marker) -> (bytes read, lines counted): only new lines are parsed


def count_lines(path, marker, accept=lambda line: True):
    """Number of lines of the jsonl `path` that contain `marker` (bytes) and pass accept(line)."""
    pos, n = _COUNTS.get((path, marker), (0, 0))
    try:
        with open(path, "rb") as f:
            f.seek(pos)
            data = f.read()
    except OSError:
        return n or None
    end = data.rfind(b"\n") + 1  # leave a half-written last line for the next time
    n += sum(1 for line in data[:end].splitlines() if marker in line and accept(line))
    _COUNTS[(path, marker)] = (pos + end, n)
    return n or None


def claude_prompt(line):
    """True for a prompt the user typed (a user line that holds text, not a tool result)."""
    try:
        c = json.loads(line)["message"]["content"]
    except (ValueError, KeyError, TypeError):
        return False
    return isinstance(c, str) or any(b.get("type") == "text" for b in c if isinstance(b, dict))


def claude_error(tail):
    """(epoch, text) of the last API error message (isApiErrorMessage) in a transcript tail, else None."""
    for line in reversed(tail.splitlines()):
        if '"isApiErrorMessage":true' not in line:
            continue
        try:
            d = json.loads(line)
            ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
            text = next((b.get("text", "") for b in d["message"]["content"] if b.get("type") == "text"), "")
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        return ts, (text.strip().splitlines() or ["API error"])[0][:110]
    return None


def desktop_title(session_id):
    """(title, model, id) the Claude Desktop Code tab stores for CLI session `session_id`; id is its local_... name."""
    for path in glob.glob(f"{HOME}/.config/Claude/claude-code-sessions/*/*/local_*.json"):
        try:
            with open(path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if d.get("cliSessionId") == session_id:
            return d.get("title") or "", d.get("model") or "", d.get("sessionId") or ""
    return "", "", ""


def claude_rows():
    """One row per live Claude session: the interactive CLIs, plus the background sessions a CLI forked or parked
    (kind "bg": own process, pid file, name and transcript; they are viewed through a console CLI)."""
    rows, parked, claimed = [], {}, {}  # console pid -> id of the job it shows (None: none), epoch it took it
    for path in glob.glob(f"{CLAUDE_DIR}/sessions/*.json"):
        try:
            with open(path) as f:
                d = json.load(f)
            pid = int(d["pid"])
        except (OSError, ValueError, KeyError):
            continue
        st = proc_stat(pid)
        # pid reuse guard: procStart in the file == starttime in /proc
        if not st or str(st[2]) != str(d.get("procStart")):
            continue
        mode = d.get("kind", "interactive")
        if mode not in ("interactive", "bg"):
            continue
        if mode == "interactive":
            parked[pid] = d.get("parkedJobId")
            claimed[pid] = (d.get("updatedAt") or d["startedAt"]) / 1000
        ts = (d.get("statusUpdatedAt") or d.get("updatedAt") or d["startedAt"]) / 1000
        cwd = d.get("cwd", "")
        name, model = d.get("name") or os.path.basename(cwd), ""
        kind, url = "claude", None
        if str(d.get("entrypoint", "")).startswith("claude-desktop"):  # Code tab of the desktop app
            kind = "claude-desktop"
            title, model, local_id = desktop_title(d.get("sessionId", ""))
            name = title or name
            # the app's deep link that opens exactly this session (its window alone shows whichever tab was last)
            url = f"claude://code/continue?session={local_id}" if local_id.startswith("local_") else None
        tmodel, ctx, turns, err, ended, replied, cache = claude_transcript(d.get("sessionId", ""))
        if mode == "bg" and not (tmodel or ctx or turns):  # a spare worker nobody uses yet
            continue
        # a new session in a running CLI (/clear...) starts later than the process
        started = max(d["startedAt"] / 1000, claude_session_start(d.get("sessionId", "")) or 0)
        # the CLI sometimes leaves "busy"/"shell" behind when a turn ends right after a Bash call: a turn end
        # stamped after the status means nothing has run since, so the session is idle whatever the file says
        busy = d.get("status") in ("busy", "shell") and not (ended and ended > ts)
        # local commands (/status...) bump the status date without calling the model: an idle age counts from
        # the last reply
        since = min(ts, replied) if replied and not busy else ts
        row = Row(kind, name, cwd, pid, busy, since, d.get("status", "") if busy else "",
                  model or tmodel, ctx=ctx, started=started, turns=turns, error=err,
                  # permission prompt, question, open dialog...
                  waiting=d.get("waitingFor") or "input" if d.get("status") == "waiting" else "", url=url,
                  provider="anthropic")  # Claude Code always runs on Anthropic
        if cache:
            row.cache_until, row.cache_at = cache
            row.cache_source = "proven"
        # the job id names the job (parkedJobId points to it); it differs from the session id once forked
        row.bg_short = (d.get("jobId") or d.get("sessionId", "")[:8]) if mode == "bg" else None
        rows.append(row)
    displaced = follow_attaches(parked, claimed, {r.bg_short for r in rows if r.bg_short})
    rows = [r for r in rows if r.pid not in displaced]
    link_bg_jobs(rows, [r for r in rows if r.pid in parked], parked)
    # a background session no terminal shows and that is not working is parked and may be frozen: not a live session
    rows = [r for r in rows if not (r.detached and not r.busy)]
    # a console that views a job: its own pid file stops updating (it can stay "shell" or "busy" forever), so the
    # job's row stands for the window
    viewers = {r.focus_pid for r in rows if r.bg_short}
    return [r for r in rows if r.bg_short or r.pid not in viewers]


def follow_attaches(parked, claimed, live):
    """Update `parked` (console pid -> job id) with the attaches made from the session list, and return the
    consoles that went back to that list (their job is now shown elsewhere: no session to show).
    Neither pid file changes on such an attach. Its only trace is daemon/attach-journal/<gesture>.json (console
    pid, time, message count, no job id); the count equals the one daemon/roster.json keeps for the attached job
    at its first paint. Both are undocumented Claude internals: when nothing or several jobs match, the console's
    job becomes unknown (None) rather than a guess."""
    counts = {}
    try:
        with open(f"{CLAUDE_DIR}/daemon/roster.json") as f:
            for job, w in json.load(f).get("workers", {}).items():
                n = next((m.get("msgsInJsonl") for m in w.get("firedInteractiveMarks") or []
                          if m.get("kind") == "content_paint"), None)
                if job in live and n is not None:
                    counts[job] = n
    except (OSError, ValueError, AttributeError):
        pass
    latest = {}  # console pid -> (epoch, message count) of its last attach
    for path in glob.glob(f"{CLAUDE_DIR}/daemon/attach-journal/*.json"):
        try:
            with open(path) as f:
                d = json.load(f)
            pid, at, n = int(d["pid"]), d["startedAtEpochMs"] / 1000, d.get("msgsInJsonl")
        except (OSError, ValueError, KeyError, TypeError):
            continue
        st = proc_stat(pid)
        if pid in parked and st and str(st[2]) == str(d.get("procStart")) and at > latest.get(pid, (0,))[0]:
            latest[pid] = (at, n)
    for pid, (at, n) in latest.items():
        if at > claimed[pid]:
            hit = [job for job, c in counts.items() if c == n]
            parked[pid], claimed[pid] = (hit[0] if len(hit) == 1 else None), at
    displaced = set()
    for job in live:  # a job claimed by several consoles is in the one that took it last
        cs = sorted((c for c, j in parked.items() if j == job), key=claimed.get)
        for c in cs[:-1]:
            parked[c] = None
            displaced.add(c)
    return displaced


def link_bg_jobs(rows, consoles, parked):
    """Set focus_pid (the console that shows it) or detached on each background job row.
    1. A console whose parkedJobId is the job's id shows it.
    2. A console only writes parkedJobId when it parks: if it then moves to another job (a /bg or /new inside
       the job's view), its pid file keeps a job that no longer runs. Such a stale console is linked to the one
       unlinked job of its folder that started after it; with two candidates on either side nothing is linked
       (a wrong link would glue two sessions into one row)."""
    jobs = [r for r in rows if r.bg_short]
    for row in jobs:
        row.focus_pid = next((c.pid for c in consoles if parked.get(c.pid) == row.bg_short), None)
    live = {r.bg_short for r in jobs}
    stale = [c for c in consoles if parked.get(c.pid) and parked[c.pid] not in live]
    loose = [r for r in jobs if r.focus_pid is None]
    for cwd in {c.cwd for c in stale}:
        here_c = [c for c in stale if c.cwd == cwd]
        here_j = [r for r in loose if r.cwd == cwd]
        if len(here_c) == 1 == len(here_j) and here_j[0].started >= here_c[0].started - 5:
            here_j[0].focus_pid = here_c[0].pid
    for row in jobs:
        row.detached = row.focus_pid is None


# ---------------------------------------------------------------- Hermes
def same_ns(pid):
    """True if `pid` shares our mount namespace (False for container processes: their files are not ours)."""
    try:
        return os.readlink(f"/proc/{pid}/ns/mnt") == os.readlink("/proc/self/ns/mnt")
    except OSError:
        return False


# `hermes <subcommand>` is not a session (`hermes gateway run`, `hermes sessions list`…): only the plain
# `hermes` / `hermes chat` TUI is one, whichever way it was started (`hermes`, or `python -m hermes_cli.main`).
HERMES_SUBCMDS = {b"chat", b"model", b"moa", b"fallback", b"secrets", b"egress", b"migrate", b"gateway",
                  b"proxy", b"lsp", b"setup", b"whatsapp", b"whatsapp-cloud", b"slack", b"send", b"login",
                  b"logout", b"auth", b"status", b"pause", b"resume", b"cron", b"sync", b"webhook", b"portal",
                  b"kanban", b"project", b"hooks", b"doctor", b"verify", b"security", b"approvals", b"dump",
                  b"debug", b"backup", b"checkpoints", b"import", b"import-agent", b"config", b"skin",
                  b"console", b"pairing", b"skills", b"bundles", b"plugins", b"curator", b"pets", b"journey",
                  b"learning", b"memory-graph", b"memory", b"tools", b"computer-use", b"mcp", b"sessions",
                  b"insights", b"monitoring", b"claw", b"version", b"update", b"uninstall", b"acp", b"profile",
                  b"completion", b"dashboard", b"serve", b"desktop", b"gui", b"logs", b"prompt-size"}


def hermes_launcher(args):
    """True if these argv hold a Hermes CLI: `python -m hermes_cli.main` or the `hermes` console script."""
    return b"hermes_cli.main" in b"\0".join(args) or (len(args) > 1 and os.path.basename(args[1]) == b"hermes")


def hermes_pids():
    pids = []
    for pid, (_, tty, _, _, cmd) in procs().items():
        args = [a for a in cmd.split(b"\0") if a]
        if not hermes_launcher(args):
            continue
        if HERMES_SUBCMDS & (set(args[-4:]) - {b"chat"}):  # a subcommand: not an interactive session
            continue
        if tty != 0 and same_ns(pid):  # has a controlling tty = interactive CLI
            pids.append(pid)
    return pids


def hermes_db(pid):
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
            if target.endswith("/state.db"):
                return target
    except OSError:
        pass
    return None


def hermes_turns(con, sid):
    return con.execute("SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'user'", (sid,)).fetchone()[0] or None


def hermes_provider(con, sid):
    """Provider that bills the session (sessions.billing_provider), "" if unknown or the column is missing."""
    try:
        return con.execute("SELECT billing_provider FROM sessions WHERE id = ?", (sid,)).fetchone()[0] or ""
    except (sqlite3.Error, TypeError):  # TypeError: no such session
        return ""


def hermes_cache(con, sid):
    """(estimated_until, last request) of the session's prompt-cache clock, or None. A compaction since the
    clock was written (more archived rows than its generation) makes the cache cold at once: until = request."""
    try:
        r = con.execute("SELECT json_extract(prompt_cache_clock, '$.estimated_until'), "
                        "json_extract(prompt_cache_clock, '$.sent_at'), json_extract(prompt_cache_clock, '$.generation'), "
                        "(SELECT COUNT(*) FROM messages WHERE session_id = s.id AND active = 0 AND compacted = 1) "
                        "FROM sessions s WHERE id = ?", (sid,)).fetchone()
    except sqlite3.Error:  # an older Hermes: no clock column
        return None
    if not r or r[0] is None:
        return None
    if r[2] is not None and r[2] != r[3]:
        return (r[1] or 0.0), r[1]
    return r[0], r[1]


def set_cache(row, cache, source):
    if cache:
        row.cache_until, row.cache_at, row.cache_source = cache[0], cache[1], source


def hermes_reason(db, sid):
    """(epoch, provider, 'HTTP 402: Insufficient Balance') from the session's last 'API call failed' line in the
    profile's logs/agent.log (the metrics file does not say why a call failed), else None."""
    path = os.path.join(os.path.dirname(db), "logs", "agent.log")
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 600_000))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if f"[{sid}]" in line and "API call failed" in line:
            m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ .*provider=(\S+) .*summary=(.*?)(?: \(request_id: [^)]*\))?$", line)
            if m:
                return time.mktime(time.strptime(m[1], "%Y-%m-%d %H:%M:%S")), m[2], m[3]
    return None


def hermes_error(db, sid):
    """(epoch, text) of the session's last failed API call in the profile's logs/api_metrics.jsonl, with the
    provider the next call went to (the fallback), else None. Hermes calls its primary first, then falls back."""
    path = os.path.join(os.path.dirname(db), "logs", "api_metrics.jsonl")
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 400_000))
            lines = f.read().decode(errors="replace").splitlines()[1:]  # first line may be cut
    except OSError:
        return None
    calls = []
    for line in lines:
        if sid in line:
            try:
                d = json.loads(line)
                calls.append((d["ts"], d["provider"], d.get("error")))
            except (ValueError, KeyError, TypeError):
                pass
    failed = [c for c in calls if c[2]]
    why = hermes_reason(db, sid)
    if not failed:
        return (why[0], f"{why[1]} failed ({why[2]})") if why else None
    ts, prov, err = failed[-1]
    status = f" ({err['status']})" if isinstance(err, dict) and err.get("status") else ""
    if why and why[1] == prov and abs(why[0] - ts) < 120:
        status = f" ({why[2]})"
    nxt = next((c[1] for c in calls if c[0] > ts), prov)
    return ts, f"{prov} failed{status}" + (f" → fell back to {nxt}" if nxt != prov else "")


GATE_AFTER = 15  # s: a tool call with no result for this long, and no tool process running, is a confirmation gate


def tool_running(pid, table=None):
    """True if `pid` has a descendant that is not a multiprocessing worker (Hermes keeps one idle):
    a tool command is running, so the agent is not waiting for the user."""
    table = procs() if table is None else table
    kids = {}
    for k, st in table.items():
        kids.setdefault(st[0], []).append(k)
    stack = list(kids.get(pid, []))
    while stack:
        k = stack.pop()
        if b"multiprocess" not in table[k][4]:
            return True
        stack += kids.get(k, [])
    return False


def hermes_gate(pid, since, role, tool_calls):
    """'terminal: rm -rf x': the pending tool call when Hermes seems to wait for the user to confirm it.
    The CLI prompt leaves no trace on disk, so this is inferred: the last message is a tool call nobody
    answered for GATE_AFTER s and no tool process runs for it (can be wrong for a slow in-process tool)."""
    if role != "assistant" or not tool_calls or time.time() - since < GATE_AFTER or tool_running(pid):
        return ""
    try:
        f = json.loads(tool_calls)[0]["function"]
        args = json.loads(f.get("arguments") or "{}")
        return f"{f['name']}: " + str(args.get("command") or args or "")[:90].replace("\n", " ")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return "confirmation"


def hermes_ctx(model_config):
    """Context tokens of the last API call, from the session's usage anchor (None if absent)."""
    try:
        a = json.loads(model_config or "{}").get("_usage_anchor") or {}
        return int(a["prompt_tokens"]) + int(a.get("completion_tokens") or 0)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def msg_busy(role, tool_calls):
    """user msg / tool result / assistant asking for tools => still working."""
    return role in ("user", "tool") or bool(tool_calls)


def electron_main(pid, names, cmd=None):
    """True if `pid` is the main (non --type=) process of an Electron app whose exe is in `names`."""
    try:
        exe = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
        if cmd is None:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read()
        return exe in names and b"--type=" not in cmd
    except OSError:
        return False


def electron_app(names):
    """Pid of the running Electron app whose exe is in `names`, else None."""
    return next((pid for pid, st in procs().items() if electron_main(pid, names, st[4])), None)


def hermes_desktop_rows():
    """Open conversations of the Hermes desktop app (only while the app runs).

    Sessions live in the active profile's state.db with created_source 'desktop' (legacy: source
    'desktop'/'gui'); ended_at IS NULL means open. A session no window watched for 5 minutes is stamped
    ended 'ws_orphan_reap' (or 'agent_close') yet reopened by its next message, so it still counts as open.
    Sessions untouched since before the app started are ignored (stale)."""
    app = electron_app(("Hermes", "hermes-desktop"))
    if not app:
        return []
    started = proc_start_epoch(app) or time.time()
    rows = []
    # The app can switch profile at any time (active-profile.json goes stale): scan them all.
    for db in [f"{HERMES_DIR}/state.db"] + glob.glob(f"{HERMES_DIR}/profiles/*/state.db"):
        m = re.search(r"/profiles/([^/]+)/state\.db$", db)
        prof = m.group(1) if m else "default"
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
            for sid, title, model, cwd, act, mc, t0 in con.execute(
                    "SELECT id, title, model, cwd, COALESCE(last_activity_at, started_at), model_config, "
                    "started_at FROM sessions "
                    "WHERE (ended_at IS NULL OR end_reason IN ('ws_orphan_reap', 'agent_close')) "
                    "AND archived = 0 AND hidden = 0 "
                    "AND (created_source = 'desktop' OR source IN ('desktop', 'gui'))").fetchall():
                m = con.execute("SELECT timestamp, role, tool_calls FROM messages WHERE session_id = ? "
                                "ORDER BY timestamp DESC LIMIT 1", (sid,)).fetchone()
                since = m[0] if m else act
                if since >= started - 5:
                    rows.append(row := Row("hermes-desktop", f"{prof} · {title or 'new chat'}", cwd or "",
                                    app, bool(m) and msg_busy(m[1], m[2]), since, model=model or "",
                                    ctx=hermes_ctx(mc), started=t0, turns=hermes_turns(con, sid),
                                    error=hermes_error(db, sid), url=f"hermes://open/{sid}",
                                    provider=hermes_provider(con, sid)))
                    set_cache(row, hermes_cache(con, sid), "hermes")
            con.close()
        except sqlite3.Error:
            pass
    return rows


def hermes_tty_session(db, pid, started):
    """Session id the CLI `pid` works on, from the file Hermes keeps per terminal
    (<profile>/terminal-sessions/tty-dev-pts-N, rewritten on /new), or None when absent or older than the process."""
    try:
        tty = os.readlink(f"/proc/{pid}/fd/0")
        name = "tty-" + tty.strip("/").replace("/", "-")
        with open(os.path.join(os.path.dirname(db), "terminal-sessions", name)) as f:
            d = json.load(f)
        return d["session_id"] if d.get("ts", 0) >= started - 5 else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def hermes_birth(sid, started_at):
    """When the CLI created session `sid`, as an epoch.

    The CLI names a session when it starts (and on /new) after that moment in local time,
    `20261217_200648_3b00c0`, but writes its row only with the first message: `started_at` is when the
    user first typed, minutes or hours later. The id is the one date that marks the process. An id of
    another shape falls back to `started_at`."""
    m = re.match(r"(\d{8}_\d{6})_", sid or "")
    if m:
        try:
            return time.mktime(time.strptime(m.group(1), "%Y%m%d_%H%M%S"))
        except (ValueError, OverflowError):
            pass
    return started_at


def hermes_assign(db, procs):
    """{pid: session id}: the session each CLI process (pid, start epoch, cwd) of one profile db works on.
    This is the fallback: hermes_tty_session reads the exact session of a CLI's terminal and beats it.
    Without that file, several CLIs share the db and often the folder, and Hermes records no pid per session, so:
    1. a session born within half a minute of a process in its folder is that process's own: the closest
       pairs are matched first, across every process at once, so two CLIs started seconds apart each
       get theirs;
    2. a process left without one takes the most recently active unclaimed session of its folder with
       activity since it started (a resumed session is older than its process);
    3. a session without a folder (what /new inside a running CLI creates) goes to the process whose
       current session went quiet just before it began (runtime/active_sessions.json cannot help: its ids
       are not the ones in the db).
    Step 1 used to go process by process, newest first, with step 2 as its fallback: a CLI just opened,
    with no chat yet, then took the busy session of an older CLI in the same folder, and every row of
    that folder named the wrong session — a click on a row went to another terminal."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        # `created_source` is not in every schema of the session db: a missing column must not leave
        # the whole profile unreadable, so the filter is only added when it exists.
        cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
        desktop = " AND COALESCE(s.created_source, '') != 'desktop'" if "created_source" in cols else ""
        # newer Hermes writes source 'local' and the origin in created_source
        local = " OR (s.source = 'local' AND s.created_source = 'cli')" if "created_source" in cols else ""
        sessions = con.execute(
            "SELECT s.id, s.started_at, s.cwd, MAX(m.timestamp) FROM sessions s JOIN messages m ON m.session_id = s.id "
            f"WHERE (s.source IN ('cli', 'desktop', 'gui'){local}){desktop} "
            "GROUP BY s.id HAVING MAX(m.timestamp) >= ?", (min(p[1] for p in procs) - 5,)).fetchall()
        con.close()
    except sqlite3.Error:
        return {}
    chosen, claimed = {}, set()  # pid -> (id, started_at, cwd, last message epoch)
    pairs = sorted((abs(hermes_birth(x[0], x[1]) - started), -started, pid, x)
                   for pid, started, cwd in procs for x in sessions
                   if x[2] == cwd and x[3] >= started - 5 and abs(hermes_birth(x[0], x[1]) - started) <= 30)
    for _, _, pid, x in pairs:  # closest birth first
        if pid not in chosen and x[0] not in claimed:
            chosen[pid] = x
            claimed.add(x[0])
    for pid, started, cwd in sorted(procs, key=lambda p: -p[1]):  # newest process first
        own = [x for x in sessions if x[2] == cwd and x[3] >= started - 5 and x[0] not in claimed]
        if pid not in chosen and own:
            chosen[pid] = max(own, key=lambda x: x[3])
            claimed.add(chosen[pid][0])
    for n in sorted((x for x in sessions if not x[2] and x[0] not in claimed), key=lambda x: x[1]):
        # A fresh process with no session yet whose start is near this session's birth owns it: Hermes may date
        # a session up to a couple of minutes before its process shows up.
        fresh = [pid for pid, started, _ in procs if pid not in chosen and abs(n[1] - started) <= 120]
        cands = fresh or [pid for pid, started, _ in procs
                          if n[3] >= started - 5 and (pid not in chosen or chosen[pid][3] <= n[1] + 5)]
        if fresh:
            pid = min(fresh, key=lambda c: abs(n[1] - next(st for q, st, _ in procs if q == c)))
            chosen[pid] = n
            claimed.add(n[0])
        elif cands:
            pid = max(cands, key=lambda c: chosen[c][3] if c in chosen else 0)
            chosen[pid] = n
            claimed.add(n[0])
    return {pid: x[0] for pid, x in chosen.items()}


def hermes_rows():
    procs = {}  # db -> [(pid, start epoch, cwd)]
    for pid in hermes_pids():
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = ""
        procs.setdefault(hermes_db(pid), []).append((pid, proc_start_epoch(pid) or time.time(), cwd))
    rows = []
    for db, plist in procs.items():
        mine = hermes_assign(db, plist) if db else {}
        # the per-terminal file is exact: it beats the guess, and a session it pins is no other CLI's
        exact = {pid: sid for pid, started, _ in plist if db and (sid := hermes_tty_session(db, pid, started))}
        mine = {pid: sid for pid, sid in mine.items() if sid not in exact.values()} | exact
        profile = "default"
        m = re.search(r"/profiles/([^/]+)/state\.db$", db or "")
        if m:
            profile = m.group(1)
        for pid, started, cwd in plist:
            since, busy, title, model, ctx, t0, turns, err = started, False, "", "", None, started, None, None
            gate, provider, cache = "", "", None
            if mine.get(pid):
                try:
                    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
                    r = con.execute(
                        "SELECT m.timestamp, m.role, m.tool_calls, s.title, s.model, s.model_config, s.started_at, s.id "
                        "FROM messages m JOIN sessions s ON s.id = m.session_id WHERE s.id = ? "
                        "ORDER BY m.timestamp DESC LIMIT 1", (mine[pid],)).fetchone()
                    if r:
                        turns, err = hermes_turns(con, r[7]), hermes_error(db, r[7])
                        provider = hermes_provider(con, r[7])
                        cache = hermes_cache(con, r[7])
                    con.close()
                    if r:
                        since, title, model, ctx, t0 = r[0], r[3] or "", r[4] or "", hermes_ctx(r[5]), r[6]
                        # user msg / tool result / assistant asking for tools => still working
                        busy = msg_busy(r[1], r[2])
                        gate = hermes_gate(pid, r[0], r[1], r[2])
                        busy = busy and not gate
                except sqlite3.Error:
                    pass
            rows.append(row := Row("hermes", f"{profile}" + (f" · {title}" if title else ""),
                                   cwd, pid, busy, since, model=model, ctx=ctx, started=t0, turns=turns, error=err,
                                   waiting=gate, provider=provider))
            set_cache(row, cache, "hermes")
    return rows


# ---------------------------------------------------------------- OpenCode
OPENCODE_SUBCMDS = {b"upgrade", b"update", b"uninstall", b"acp", b"api", b"debug", b"auth", b"mcp",
                    b"plugin", b"models", b"stats", b"mini", b"run", b"session", b"service",
                    b"reload", b"pair", b"serve"}


def opencode_tuis():
    """[(pid, session id or None)] of running `opencode` TUIs: tty, no subcommand (the
    `serve --service` background server and `run` are not TUIs). `-s ID` pins the session."""
    tuis = []
    for pid, (_, tty, _, comm, cmd) in procs().items():
        args = cmd.split(b"\0")[1:]
        if comm == "opencode" and (args[:1] or [b""])[0] not in OPENCODE_SUBCMDS and tty != 0 and same_ns(pid):
            sid = next((a.decode() for p, a in itertools.pairwise(args) if p in (b"-s", b"--session")), None)
            tuis.append((pid, sid))
    return tuis


OPENCODE_STALL = 10  # s without a write while a tool runs: the tool most likely waits for an approval or an answer


def opencode_stalled(con, sid, msg):
    """True if the assistant message `msg` of session `sid` ends on a running tool and neither the session nor
    its child sessions wrote anything for OPENCODE_STALL s. OpenCode keeps pending approvals in its server's
    memory only, so this is a guess: a long silent command looks the same."""
    content = msg.get("content") or []
    if not content or (content[-1].get("state") or {}).get("status") != "running":
        return False
    if content[-1].get("name") in ("subagent", "task"):  # a subagent's work is not written until it finishes
        return False
    last = con.execute(
        "WITH RECURSIVE tree(id) AS (SELECT ? UNION SELECT s.id FROM session_v2 s JOIN tree t ON s.parent_id = t.id) "
        "SELECT MAX(time_updated) FROM session_message WHERE session_id IN (SELECT id FROM tree)", (sid,)).fetchone()[0]
    return bool(last) and time.time() - last / 1000 >= OPENCODE_STALL


def opencode_rows():
    """One row per OpenCode TUI. TUIs are clients of a shared background server, so there is no
    per-process session file/fd: the session is the top-level one in the process cwd (session_v2)
    active since the process started (prefer one created since; each session goes to one TUI).
    State comes from the last session_message: type 'idle' = idle since then, else busy.
    No session activity yet = idle since the TUI started."""
    tuis = opencode_tuis()
    if not tuis:
        return []
    try:
        con = sqlite3.connect(f"file:{OPENCODE_DIR}/opencode.db?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return []
    claimed, rows = set(), []
    for pid, pinned in sorted(tuis, key=lambda t: -(proc_start_epoch(t[0]) or 0)):  # newest TUI first
        started = proc_start_epoch(pid) or time.time()
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            continue
        sess = None
        try:
            def query(where, *params):
                return con.execute(
                    "SELECT s.id, s.title, s.model, s.time_created, m.type, m.time_created FROM session_v2 s "
                    "JOIN session_message m ON m.session_id = s.id AND m.seq = (SELECT MAX(seq) FROM "
                    "session_message WHERE session_id = s.id AND type IN ('user', 'assistant', 'compaction', 'idle')) "
                    f"WHERE {where} ORDER BY m.time_created DESC", params).fetchall()
            t0 = (started - 5) * 1000
            cands = [c for c in query("s.directory = ? AND s.parent_id IS NULL AND s.time_archived IS NULL "
                                      "AND m.time_created >= ?", cwd, t0) if c[0] not in claimed]
            sess = next((c for c in cands if c[3] >= t0), cands[0] if cands else None)
            if sess:
                claimed.add(sess[0])
            elif pinned:  # `-s ID` resumed, no activity since: show it, but don't claim it
                sess = next(iter(query("s.id = ?", pinned)), None)
        except sqlite3.Error:
            pass
        since, busy, title, model, ctx, t0, turns, err = started, False, "new session", "", None, started, None, None
        gate, provider, cache = "", "", None
        if sess:
            since, busy, title = sess[5] / 1000, sess[4] != "idle", sess[1] or "new session"
            t0 = sess[3] / 1000
            try:
                turns = con.execute("SELECT COUNT(*) FROM session_message WHERE session_id = ? AND type = 'user'",
                                    (sess[0],)).fetchone()[0] or None
                model = json.loads(sess[2] or "{}").get("id", "")
                last = con.execute("SELECT data, time_created FROM session_message WHERE session_id = ? AND "
                                   "type = 'assistant' ORDER BY seq DESC LIMIT 1", (sess[0],)).fetchone()
                msg = json.loads(last[0]) if last else {}
                if busy and opencode_stalled(con, sess[0], msg):
                    gate, busy = "approval?", False
                # the provider sits under "model" in the message data (not at the top level)
                provider = (msg.get("model") or {}).get("providerID", "") if isinstance(msg.get("model"), dict) else ""
                done_at = (msg.get("time") or {}).get("completed")
                if done_at:  # assumed: Anthropic's 5 min default, else the OpenAI-format 30 min
                    cache = (done_at / 1000 + (300 if "claude" in model.lower() else 1800), done_at / 1000)
                e = msg.get("error")
                if isinstance(e, dict) and e.get("type") != "aborted":  # aborted = the user hit escape
                    err = (last[1] / 1000, f"{e.get('type', 'error')}: {str(e.get('message', ''))[:90]}")
                # the message being written has no token count yet: size the context from the last finished one
                done = con.execute("SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant' "
                                   "AND json_extract(data, '$.tokens') IS NOT NULL ORDER BY seq DESC LIMIT 1",
                                   (sess[0],)).fetchone()
                tok = (json.loads(done[0]) if done else {}).get("tokens") or {}
                cache = tok.get("cache") or {}
                ctx = sum(int(tok.get(k) or 0) for k in ("input", "output", "reasoning")) + \
                    int(cache.get("read") or 0) + int(cache.get("write") or 0) or None
            except (ValueError, TypeError, AttributeError, sqlite3.Error):
                pass
        rows.append(Row("opencode", title, cwd, pid, busy, since, model=model, ctx=ctx, started=t0, turns=turns,
                        error=err, waiting=gate, provider=provider))
        set_cache(rows[-1], cache, "assumed")
    con.close()
    return rows


# ---------------------------------------------------------------- Codex


def codex_threads(where, args=()):
    """(id, rollout_path, cwd, title, model, updated_epoch, created_epoch, model_provider) of threads in
    state_*.sqlite matching the SQL `where` (no archived ones, no guardian/subagent threads)."""
    dbs = sorted(glob.glob(f"{CODEX}/state_*.sqlite"))
    try:
        con = sqlite3.connect(f"file:{dbs[-1]}?mode=ro", uri=True, timeout=1)
        rows = con.execute("SELECT id, rollout_path, cwd, COALESCE(NULLIF(name, ''), title), model, "
                           "updated_at_ms / 1000.0, created_at_ms / 1000.0, model_provider FROM threads WHERE archived = 0 "
                           f"AND source NOT LIKE '{{%' AND {where}", args).fetchall()
        con.close()
        return rows
    except (IndexError, sqlite3.Error):
        return []


def codex_rollout(path):
    """(last event epoch, busy, model, context tokens, context window) from the tail of a rollout jsonl; None if unreadable or a
    Claude session the app merely imported (its only turn id is 'external-import-*')."""
    try:
        with open(path, "rb") as f:
            start = max(0, os.path.getsize(path) - 256_000)
            f.seek(start)
            lines = f.read().decode(errors="replace").splitlines()[bool(start):]  # first line may be cut
    except OSError:
        return None
    since = busy = model = usage = None
    for line in reversed(lines):
        try:
            d = json.loads(line)
            p, kind = d["payload"], d["type"]
            ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        since = since or ts
        if kind == "event_msg" and usage is None and p.get("type") == "token_count" and p.get("info"):
            usage = p["info"]
        if kind == "turn_context" and model is None:
            model = p.get("model") or ""
        # a turn without task_complete / turn_aborted yet is still running
        if kind == "event_msg" and busy is None and p.get("type") in ("task_started", "task_complete", "turn_aborted"):
            if str(p.get("turn_id", "")).startswith("external-import"):
                return None
            busy = p["type"] == "task_started"
        if busy is not None and model is not None and usage is not None:
            break
    usage = usage or {}
    ctx = (usage.get("last_token_usage") or {}).get("total_tokens")
    return (since, bool(busy), model or "", ctx, usage.get("model_context_window")) if since else None


def codex_row(kind, pid, thread, cwd=""):
    tid, path, tcwd, title, model, _, created, provider = thread
    ro = codex_rollout(path)
    if not ro:
        return None
    title = (title.strip().splitlines() or [""])[0]
    row = Row(kind, (title[:70] + ("…" if len(title) > 70 else "")) or "new chat", tcwd or cwd, pid,
              ro[1], ro[0], model=ro[2] or model or "", ctx=ro[3], window=ro[4], started=created,
              turns=count_lines(path, b'"type":"task_started"'),
              url=f"codex://threads/{tid}" if kind == "codex-desktop" else None, provider=provider or "")
    # Codex sends no prompt_cache_options ttl by default (an optional per-turn PromptCacheTtl): the 30 min rule
    set_cache(row, (ro[0] + 1800, ro[0]), "assumed")
    return row


def codex_desktop_rows():
    """Threads of the Codex app (ChatGPT desktop) with activity since the app started.

    Its `codex app-server` (no tty) owns them. At every start the app also re-imports Claude
    sessions as threads: codex_rollout drops those until the user really continues them."""
    app = electron_app(("ChatGPT",))
    if not app:
        return []
    started = proc_start_epoch(app) or time.time()
    rows = [codex_row("codex-desktop", app, t)
            for t in codex_threads("updated_at_ms / 1000.0 >= ?", (started - 5,))]
    return [r for r in rows if r and r.since >= started - 5]


def codex_pids():
    """Interactive Codex TUIs: a `codex` binary with a tty (app-server / exec-server have none)."""
    pids = []
    for pid, (_, tty, _, _, cmd) in procs().items():
        args = cmd.split(b"\0")
        if os.path.basename(args[0]) == b"codex" and not {b"app-server", b"exec"} & set(args) and tty != 0 and same_ns(pid):
            pids.append(pid)
    return pids


def codex_rows():
    """One row per interactive Codex CLI. Its thread is the one whose thread-writer-locks/<id>.lock
    it holds open (in-process mode), else the cli thread in its cwd touched since it started (a TUI
    attached to the shared app-server daemon holds no lock)."""
    rows = []
    for pid in codex_pids():
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
            fds = [os.readlink(f"/proc/{pid}/fd/{fd}") for fd in os.listdir(f"/proc/{pid}/fd")]
        except OSError:
            continue
        ids = [m.group(1) for m in (re.search(r"/thread-writer-locks/([^/]+)\.lock$", t) for t in fds) if m]
        started = proc_start_epoch(pid) or time.time()
        found = codex_threads(f"id IN ({','.join('?' * len(ids))})", ids) if ids else []
        found = found or codex_threads("source = 'cli' AND cwd = ? AND updated_at_ms / 1000.0 >= ?",
                                       (cwd, started - 5))
        cand = [r for r in (codex_row("codex", pid, t, cwd) for t in found) if r]
        if cand:
            rows.append(max(cand, key=lambda r: r.since))
    return rows


# ---------------------------------------------------------------- Antigravity
AGY_BUSY = ("CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_BUSY", "CASCADE_RUN_STATUS_CANCELING")
AGY_LOCK = re.compile(r"/antigravity-cli/presence/([^/]+)\.lock$")


def agy_when(text):
    """Epoch of an Antigravity timestamp ('2026-12-17 23:28:49.462160832+00:00'), else None: Python 3.10's
    fromisoformat wants at most 6 digits of fraction, and no Z."""
    m = re.match(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)(?:\.(\d+))?(.*)", text or "")
    if not m:
        return None
    try:
        frac = (m.group(2) or "")[:6].ljust(6, "0")
        return datetime.fromisoformat(f"{m.group(1)}.{frac}{(m.group(3) or '+00:00').replace('Z', '+00:00')}").timestamp()
    except ValueError:
        return None


def agy_workspace(uris):
    """Folder of a summaries row's workspace_uris ('["file:///home/theo/x"]'), '' when none."""
    try:
        first = json.loads(uris or "[]")[0]
        return urllib.parse.unquote(first[len("file://"):]) if first.startswith("file://") else ""
    except (ValueError, TypeError, IndexError):
        return ""


def agy_conversations(db, where, args=()):
    """(id, title, cwd, busy, since, app_data_dir) of the summaries matching SQL `where`; [] when the db is
    missing. `title` falls back to the preview (a new conversation has no title yet)."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        rows = con.execute(
            "SELECT conversation_id, COALESCE(NULLIF(title, ''), NULLIF(preview, '')), workspace_uris, status, "
            "not_fully_idle, last_modified_time, app_data_dir FROM conversation_summaries "
            f"WHERE {where}", args).fetchall()
        con.close()
    except sqlite3.Error:
        return []
    out = []
    for cid, title, uris, status, not_idle, modified, appdir in rows:
        since = agy_when(modified)
        if since is not None:
            out.append((cid, title or "", agy_workspace(uris), status in AGY_BUSY or bool(not_idle), since, appdir))
    return out


def agy_name(title):
    """(what a row shows for a conversation title): first line, 70 chars."""
    first = (title.strip().splitlines() or [""])[0]
    return (first[:70] + ("…" if len(first) > 70 else "")) or "new chat"


def pb_varint(data, i):
    """(value, next index) of the protobuf varint at `data[i]`."""
    n = shift = 0
    while True:
        c = data[i]
        i += 1
        n |= (c & 0x7F) << shift
        if not c & 0x80:
            return n, i
        shift += 7


def pb_fields(data):
    """[(field number, payload)] of a protobuf message: varint fields as int, length-delimited as bytes,
    fixed fields as raw bytes. [] when the bytes are not a clean message (no schema on disk: a change in
    Antigravity then costs the detail fields, not the row)."""
    out, i, data = [], 0, data or b""
    try:
        while i < len(data):
            key, i = pb_varint(data, i)
            field, wire = key >> 3, key & 7
            if wire == 0:
                value, i = pb_varint(data, i)
            elif wire == 2:
                size, i = pb_varint(data, i)
                if i + size > len(data):
                    return []
                value, i = data[i:i + size], i + size
            elif wire == 1:
                value, i = data[i:i + 8], i + 8
            elif wire == 5:
                value, i = data[i:i + 4], i + 4
            else:
                return []
            if i > len(data):
                return []
            out.append((field, value))
    except IndexError:
        return []
    return out


def pb_one(fields, field):
    """First payload of field `field`, else None."""
    return next((v for f, v in fields if f == field), None)


def agy_usage(blob):
    """(model, context tokens, context window) of a gen_metadata blob, whose field 1 holds 19 = the model
    name and 9 { 10 { 1 = prompt tokens, 4 = window } }."""
    meta = pb_fields(pb_one(pb_fields(blob), 1))
    model = pb_one(meta, 19)
    usage = {f: v for f, v in pb_fields(pb_one(pb_fields(pb_one(meta, 9)), 10)) if isinstance(v, int)}
    return (model.decode(errors="replace") if isinstance(model, bytes) else "", usage.get(1), usage.get(4))


def agy_details(db):
    """(model, context tokens, context window, start epoch, user turns) of a conversation db, else None.
    The model and the prompt size come from its latest gen_metadata, the start from step 0's Timestamp
    (field 1), and every step_type 14 row is one of the user's prompts."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        gen = con.execute("SELECT data FROM gen_metadata ORDER BY idx DESC LIMIT 1").fetchone()
        meta = con.execute("SELECT metadata FROM steps WHERE idx = 0").fetchone()
        turns = con.execute("SELECT count(*) FROM steps WHERE step_type = 14").fetchone()[0]
        con.close()
    except (sqlite3.Error, TypeError):
        return None
    model, ctx, window = agy_usage(gen[0] if gen else b"")
    stamp = pb_one(pb_fields(meta[0] if meta else b""), 1)
    ts = {f: v for f, v in pb_fields(stamp) if isinstance(v, int)} if isinstance(stamp, bytes) else {}
    started = ts[1] + ts.get(2, 0) / 1e9 if 1 in ts else None
    return model, ctx, window, started, turns or None


def agy_row(kind, pid, cid, title, cwd, busy, since, folder):
    """A row of the Antigravity CLI (`folder` antigravity-cli) or app (antigravity): its conversation db
    beside the summaries one carries the model, prompt size, start and prompt count."""
    model, ctx, window, started, turns = agy_details(
        os.path.join(ANTIGRAVITY, folder, "conversations", f"{cid}.db")) or ("", None, None, None, None)
    return Row(kind, agy_name(title), cwd, pid, busy, since, model=model, ctx=ctx, window=window,
               started=started, turns=turns, provider="google" if model.startswith("gemini") else "")


def agy_locks(pid):
    """Conversation ids whose presence lock process `pid` holds open (an interactive `agy` holds one)."""
    try:
        paths = [os.readlink(f"/proc/{pid}/fd/{fd}") for fd in os.listdir(f"/proc/{pid}/fd")]
    except OSError:
        return []
    return [m.group(1) for m in (AGY_LOCK.search(p) for p in paths) if m]


def agy_rows():
    """One row per interactive `agy` (Antigravity CLI): the conversation whose presence/<id>.lock it holds
    open. The summaries' status is RUNNING/BUSY while a turn runs; not_fully_idle meanwhile a background task
    does."""
    db = os.path.join(ANTIGRAVITY, "antigravity-cli", "conversation_summaries.db")
    rows = []
    for pid, (_, tty, _, _, cmd) in procs().items():
        args = cmd.split(b"\0")
        if os.path.basename(args[0]) != b"agy" or tty == 0 or not same_ns(pid):
            continue
        ids = agy_locks(pid)
        if not ids:
            continue
        found = agy_conversations(db, f"conversation_id IN ({','.join('?' * len(ids))})", ids)
        if found:
            cid, title, cwd, busy, since, _ = max(found, key=lambda c: c[4])
            rows.append(agy_row("antigravity", pid, cid, title, cwd, busy, since, "antigravity-cli"))
    return rows


def agy_desktop_rows():
    """Conversations of the Antigravity app touched since it started. The app's summaries db also mirrors
    the CLI's conversations (app_data_dir 'antigravity-cli'): those are the CLI rows' business."""
    app = electron_app(("antigravity",))
    if not app:
        return []
    started = proc_start_epoch(app) or time.time()
    db = os.path.join(ANTIGRAVITY, "antigravity", "conversation_summaries.db")
    return [agy_row("antigravity-desktop", app, cid, title, cwd, busy, since, "antigravity")
            for cid, title, cwd, busy, since, _ in agy_conversations(db, "app_data_dir = 'antigravity'")
            if since >= started - 5]


SOURCE_ERRORS = {}  # source name -> error of its last read; separate from _CFG["errors"], which a config re-read rebuilds
_SOURCE_REPORTED = set()  # (name, error) already written to stderr


def source_error_lines():
    """[(status, tooltip)] for each source whose last read failed."""
    return [(f"{n}: read error", f"{n}: read error: {e}") for n, e in SOURCE_ERRORS.items()]


def all_rows():
    sources = (("claude", claude_rows), ("hermes", hermes_rows), ("hermes-desktop", hermes_desktop_rows),
               ("opencode", opencode_rows), ("codex", codex_rows), ("codex-desktop", codex_desktop_rows),
               ("agy", agy_rows), ("agy-desktop", agy_desktop_rows))
    rows, errors = [], {}
    with collecting():
        for name, fn in sources:
            try:
                rows += fn()
            except Exception as e:  # noqa: BLE001  one tool's unreadable file must not hide the others
                errors[name] = f"{type(e).__name__} {e}"
    SOURCE_ERRORS.clear()
    SOURCE_ERRORS.update(errors)
    for name, err in errors.items():
        if (name, err) not in _SOURCE_REPORTED:
            _SOURCE_REPORTED.add((name, err))
            print(f"{name}: read error: {err}", file=sys.stderr)
    apply_cache_rules(rows)
    rows.sort(key=lambda r: (not r.busy, not r.waiting, r.age))  # busy, waiting, then freshest
    return rows


def apply_cache_rules(rows, rules=None):
    """The first [[cache.rules]] matching a row (model regex, optional provider regex) sets its cache_until to
    last activity + ttl, whatever the tool said."""
    rules = config()["cache"]["rules"] if rules is None else rules
    for r in rows:
        for model, provider, ttl in rules:
            if model.search(r.model or "") and (provider is None or provider.search(r.provider or "")):
                r.cache_until, r.cache_source = (r.cache_at or r.since) + ttl, "rule"
                break


def cache_rules(raw):
    """[(model regex, provider regex or None, ttl seconds)] from [[cache.rules]]; a broken rule is skipped
    with one config error."""
    out = []
    for i, rule in enumerate(raw if isinstance(raw, list) else []):
        try:
            ttl = rule["ttl"]
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0:
                raise ValueError("ttl must be a positive number of minutes")
            prov = rule.get("provider")
            out.append((re.compile(str(rule["model"]), re.IGNORECASE), re.compile(str(prov), re.IGNORECASE) if prov else None, ttl * 60))
        except (KeyError, TypeError, AttributeError, ValueError, re.error) as e:
            config_error(f"cache rule {i + 1} ignored: {e!r}")
    return out


# ---------------------------------------------------------------- config
CONFIG = os.path.expanduser(os.environ.get("OVERSEER_CONFIG") or "~/.config/overseer/config.toml")
FIELDS = ("provider", "model", "uptime", "busy", "folder", "branch", "memory", "turns", "context", "percent", "chart")
STATE = os.path.join(os.path.dirname(CONFIG), "state.json")
OLD_CACHE = f"{HOME}/.cache/overseer"


def uninstall_targets(home, config_dir=None, cache_dir=None, config_name="config.toml"):
    """What Overseer put on this machine and still exists, as [(path, why)]. Pure: only looks."""
    config_dir = config_dir or os.path.join(home, ".config", "overseer")
    cache_dir = cache_dir or os.path.join(home, ".cache", "overseer")
    out = []
    if os.path.basename(os.path.normpath(config_dir)) == "overseer":
        if os.path.isdir(config_dir):
            out.append((config_dir, "config and saved choices"))
    else:  # custom OVERSEER_CONFIG folder: never remove the folder, only our two files
        for name, why in ((config_name, "config"), ("state.json", "saved choices")):
            if os.path.isfile(os.path.join(config_dir, name)):
                out.append((os.path.join(config_dir, name), why))
    if os.path.isdir(cache_dir):
        out.append((cache_dir, "cache (art, limits.json)"))
    desktop = os.path.join(home, ".config", "autostart", "overseer.desktop")
    try:
        with open(desktop) as f:
            if any(ln.startswith("Exec=") and "overseer.py" in ln for ln in f):
                out.append((desktop, "autostart entry"))
    except (OSError, UnicodeDecodeError):
        pass
    for uuid in EXT_UUIDS:  # current name and the one before the rename
        ext = os.path.join(home, ".local", "share", "gnome-shell", "extensions", uuid)
        if os.path.isdir(ext):
            out.append((ext, "GNOME focus extension"))
    return out


def uninstall(yes=False):
    """--uninstall: list, ask, remove. Returns the exit code."""
    targets = uninstall_targets(HOME, os.path.dirname(CONFIG), OLD_CACHE, os.path.basename(CONFIG))
    if targets:
        print("Overseer files on this machine (close Overseer first if it is running):")
        for path, why in targets:
            print(f"  {path}  ({why})")
        if not yes:
            try:
                answer = input("Remove these? [y/N] ").strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes"):
                print("nothing removed")
                return 0
    else:
        print("no Overseer files found")
    failed = False
    real_home = os.path.realpath(HOME) == os.path.realpath(os.path.expanduser(f"~{os.environ.get('USER', '')}"))
    for path, _ in targets:
        uuid = os.path.basename(path)
        if uuid in EXT_UUIDS and real_home and shutil.which("gnome-extensions"):
            subprocess.run(["gnome-extensions", "disable", uuid], capture_output=True, check=False)
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            print(f"removed {path}")
        except OSError as e:
            failed = True
            print(f"failed {path}: {e}")
    try:
        with open(os.path.join(HOME, ".claude", "statusline.sh")) as f:
            if ".cache/overseer" in f.read():
                print("remove the Overseer lines from ~/.claude/statusline.sh (see README, Account limits bar)")
    except (OSError, UnicodeDecodeError):
        pass
    print(f"delete the folder {os.path.dirname(os.path.abspath(__file__))} yourself")
    return 1 if failed else 0


# No setting lives in both files. config.toml = what the user types (colours, fields, rules).
# state.json = what the user picks by clicking (theme, timer mode, minimal on/off, hidden sessions,
# window memory). Saving config.toml (live reload) never touches state.json, and the other way round.
def load_state():
    """Everything Overseer remembers, as a dict; missing or broken file: {}."""
    try:
        with open(STATE) as f:
            state = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"overseer: ignoring broken {STATE}: {e}", file=sys.stderr)
        return {}
    return state if isinstance(state, dict) else {}


# Same rule as load_state: state.json only holds what the user picks by clicking, never config.toml keys.
def save_state(key, value):
    """Set one key. Re-reads the file first: two boards can run at once and each keeps the other's keys."""
    state = load_state()
    state[key] = value
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(STATE + ".tmp", STATE)


def migrate_state(cache_dir, state_path):
    """One time: move the old theme / hidden.json / windows.json of cache_dir into state_path, then delete them."""
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    if any(k in state for k in ("theme", "hidden", "windows")):
        return
    old = {"theme": os.path.join(cache_dir, "theme"), "hidden": os.path.join(cache_dir, "hidden.json"),
           "windows": os.path.join(cache_dir, "windows.json")}
    found = [k for k, path in old.items() if os.path.exists(path)]
    if not found:
        return
    for k in found:
        try:
            with open(old[k]) as f:
                state[k] = f.read().strip() if k == "theme" else json.load(f)
        except (OSError, ValueError):
            pass  # unreadable: dropped, like the loaders would
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(state_path + ".tmp", state_path)
    for k in found:
        os.remove(old[k])


ZOOM_MIN, ZOOM_MAX = 0.7, 2.0  # Ctrl+wheel / Ctrl +/-/0, in steps of 0.1


def clamp_zoom(f):
    """A zoom factor kept in range and on the 0.1 grid; junk from state.json: 1.0."""
    try:
        f = float(f)
    except (TypeError, ValueError):
        return 1.0
    return round(min(ZOOM_MAX, max(ZOOM_MIN, f)), 1)


def scale_css(css, factor):
    """Every `font-size: Npx` of the CSS (str or bytes) times factor, rounded to a whole px."""
    def one(m):
        return f"font-size: {max(1, round(float(m.group(1)) * factor))}px"
    text = css.decode() if isinstance(css, bytes) else css
    out = re.sub(r"font-size:\s*(\d+(?:\.\d+)?)px", one, text)
    return out.encode() if isinstance(css, bytes) else out


def load_theme():
    name = load_state().get("theme")
    return name if name in THEMES else "dark"


def save_theme(name):
    save_state("theme", name)


DEFAULT_CONFIG = {
    # in the file: minutes; here, after merge_config: seconds. 2nd step = yellow, 3rd = red (level names)
    "colors": {"steps": [[0, "#22c55e"], [300, "#f5c518"], [3600, "#ef4444"], [14400, "#3a1a10"]],
               "busy": "#3b82f6", "waiting": "#a855f7"},
    "fields": {**dict.fromkeys(FIELDS, True), "align": "right"},
    "hide": {"after": 0},  # hide idle sessions (not waiting) after N s; 0 = never
    # what one line shows in minimal mode (on/off is a click, kept in state.json)
    "minimal": {"timer": True, "logo": True, "name": True, "provider": False, "model": False, "sign": True},
    "cache": {"rules": []},  # compiled [(model re, provider re or None, ttl s)]
    # countdown colour by time LEFT (file: minutes, here: seconds); timer mode itself is a click (state.json)
    "timer": {"countdown_steps": [[0, "#ef4444"], [300, "#f5c518"], [900, "#22c55e"]]},
}
CONFIG_TEMPLATE = """# Overseer config. Reloaded live: save and the board updates.
# No setting lives in both files: this file = what you type (colours, fields, rules);
# state.json next to it = what you pick by clicking (theme, hidden sessions, windows...), written by Overseer.

[colors]
# [idle minutes, colour]; colours are "#rrggbb"; between two steps the colour fades.
# steps 2 and 3 are also the yellow / red levels (--list, --next).
steps = [[0, "#22c55e"], [5, "#f5c518"], [60, "#ef4444"], [240, "#3a1a10"]]
busy = "#3b82f6"     # working
waiting = "#a855f7"  # waits for your approval / answer

[fields]  # what each row shows; columns stay aligned when you turn some off
provider = true  # who bills the model, in its pill: "anth opus-5-5" (or, oai, deep...)
model = true
uptime = true
busy = true      # busy share over 30 min
folder = true
branch = true
memory = true
turns = true
context = true
percent = true   # context % of the window
chart = true
align = "right"  # small fields: "right" or "left" (next to the name / folder)

[hide]
after = 0  # hide idle sessions after N minutes (0 = never)

[minimal]  # what one line shows in minimal mode (toggle: ▭ button or right-click > Minimal)
timer = true
logo = true
name = true      # session name
provider = false
model = false
sign = true      # ⚠ error / ? waits for you

[cache]
# First matching rule wins. Regex on the model id, optional regex on the provider id (anthropic, openrouter...).
# ttl in minutes. A rule beats what the tool itself reports.
# [[cache.rules]]
# model = "deepseek"
# provider = "^deepseek$"
# ttl = 240

[timer]  # display mode (age / countdown / underline): right-click > Timer
# countdown and underline colour: [minutes of cache LEFT, colour]
countdown_steps = [[0, "#ef4444"], [5, "#f5c518"], [15, "#22c55e"]]
"""
FULL_W, MINI_W = 540, 300  # default window width: full rows / minimal mode
_CFG = {"mtime": None, "cfg": DEFAULT_CONFIG, "errors": []}  # errors: the problems of the file as last read


def config_error(msg):
    """Record one problem of the config file (shown in the title bar, printed once per re-read)."""
    _CFG["errors"].append(msg)


def _is_hex(c):
    return isinstance(c, str) and re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})", c) is not None


def _full_hex(c):
    c = c.lower()
    return "#" + "".join(ch * 2 for ch in c[1:]) if len(c) == 4 else c


def _colour_steps(raw, name):
    """[[seconds, '#rrggbb']] sorted from a file list of [minutes, colour], or None (with one config error)
    when the list is malformed, a minute is not a number or a colour is not #rgb / #rrggbb."""
    if not (isinstance(raw, list) and raw and all(isinstance(s, list) and len(s) == 2 for s in raw)):
        config_error(f'{name} ignored: expected a list of [minutes, "#rrggbb"]')
        return None
    out = []
    for m, c in raw:
        if isinstance(m, bool) or not isinstance(m, (int, float)) or not _is_hex(c):
            config_error(f'{name} ignored: {[m, c]!r} is not [minutes, "#rrggbb"]')
            return None
        out.append([m * 60, _full_hex(c)])
    return sorted(out)


def merge_config(user):
    """DEFAULT_CONFIG with the user's sections laid over it (unknown keys ignored)."""
    out = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
    for sec, vals in (user or {}).items():
        if sec in out and isinstance(vals, dict):
            out[sec].update({k: v for k, v in vals.items() if k in out[sec]})
    colors, tm = (user or {}).get("colors", {}), (user or {}).get("timer", {})
    for key in ("busy", "waiting"):  # these reach CSS through age_css, which reads #rrggbb
        if key in colors:
            if _is_hex(colors[key]):
                out["colors"][key] = _full_hex(colors[key])
            else:
                config_error(f'colors {key} ignored: {colors[key]!r} is not "#rrggbb"')
                out["colors"][key] = DEFAULT_CONFIG["colors"][key]
    steps = _colour_steps(colors["steps"], "colors steps") if "steps" in colors else None
    out["colors"]["steps"] = steps or DEFAULT_CONFIG["colors"]["steps"]
    cd = _colour_steps(tm["countdown_steps"], "timer countdown_steps") if "countdown_steps" in tm else None
    out["timer"]["countdown_steps"] = cd or DEFAULT_CONFIG["timer"]["countdown_steps"]
    if "after" in (user or {}).get("hide", {}):
        out["hide"]["after"] = out["hide"]["after"] * 60
    out["cache"]["rules"] = cache_rules((user or {}).get("cache", {}).get("rules", []))
    return out


def config():
    """The config, re-read when the file changes. A broken file prints why and keeps the defaults."""
    try:
        mtime = os.stat(CONFIG).st_mtime
    except OSError:
        mtime = None
    if mtime != _CFG["mtime"]:
        _CFG["mtime"] = mtime
        _CFG["cfg"] = DEFAULT_CONFIG
        _CFG["errors"] = []
        if mtime is not None:
            try:
                import tomllib
            except ImportError:
                config_error("config.toml needs Python 3.11 (tomllib); using the defaults")
            else:
                try:
                    with open(CONFIG, "rb") as f:
                        _CFG["cfg"] = merge_config(tomllib.load(f))
                except (OSError, ValueError) as e:
                    config_error(f"config {CONFIG} ignored: {e}")
        for msg in _CFG["errors"]:
            print(f"overseer: {msg}", file=sys.stderr)
    return _CFG["cfg"]


def ensure_config():
    """Write the commented template if there is no config yet; returns its path."""
    if not os.path.exists(CONFIG):
        os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
        with open(CONFIG, "w") as f:
            f.write(CONFIG_TEMPLATE)
    return CONFIG


def thresholds(cfg=None):
    """(warn, limit) seconds: the 2nd and 3rd colour steps."""
    steps = (cfg or config())["colors"]["steps"]
    return (steps[1][0] if len(steps) > 1 else 300), (steps[2][0] if len(steps) > 2 else 3600)


def _hex(rgb):
    return "#" + "".join(f"{round(c):02x}" for c in rgb)


def _rgb(h):
    h = h.lstrip("#")
    h = "".join(c * 2 for c in h) if len(h) == 3 else h
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def age_colour(sec, steps):
    """'#rrggbb' for an idle age: linear fade between the two steps around it."""
    if sec <= steps[0][0]:
        return _hex(_rgb(steps[0][1]))
    for (a, ca), (b, cb) in itertools.pairwise(steps):
        if sec < b:
            t = (sec - a) / (b - a) if b > a else 1
            return _hex(x + (y - x) * t for x, y in zip(_rgb(ca), _rgb(cb)))
    return _hex(_rgb(steps[-1][1]))


def hide_dead(rows, after):
    """Drop idle sessions (not busy, not waiting) older than `after` s; 0 keeps all."""
    return [r for r in rows if not after or r.busy or r.waiting or r.age < after]


# ---------------------------------------------------------------- colours
def level(row, warn, limit):
    if row.busy:
        return "busy"
    if row.waiting:
        return "wait"
    if row.age < warn:
        return "ok"
    if row.age < limit:
        return "warn"
    return "late"


def fmt_age(sec):
    sec = int(sec)
    if sec >= 3600:
        return f"{sec // 3600}h{sec % 3600 // 60:02d}m"
    if sec >= 60:
        return f"{sec // 60}m"
    return "<1m"


TIMER_MODES = ("age", "countdown", "underline")


def fmt_past(sec):
    """Time since the cache went cold, whole units: '-3m', '-2h', '-3d'."""
    sec = int(sec)
    return f"-{sec // 86400}d" if sec >= 86400 else f"-{sec // 3600}h" if sec >= 3600 else f"-{max(1, sec // 60)}m"


def timer_view(row, mode, now, cfg):
    """(text, colour, fill, italic) of a row's timer pill. fill: cache left 0..1 (underline mode), else None."""
    steps, colors = cfg["colors"]["steps"], cfg["colors"]
    cd_steps = cfg["timer"]["countdown_steps"]
    age = max(0, now - row.since)
    if row.busy:
        return "busy", colors["busy"], None, False
    text, colour = fmt_age(age), age_colour(age, steps)
    fill, italic = None, False
    until = row.cache_until
    left = None if until is None else until - now
    cold = left is not None and left <= 0
    if mode == "countdown":
        if left is None:
            italic = True
        elif cold:
            text, colour = "○ " + fmt_past(-left), steps[-1][1]
        else:
            text, colour = "● " + fmt_age(left), age_colour(left, cd_steps)
    else:
        if cold:  # whole hours past 1h so the pill stays short: "○ 22h"
            text = "○ " + (f"{int(age) // 3600}h" if age >= 3600 else text)
        if mode == "underline" and left is not None:
            start = row.cache_at or row.since  # when the cache was last touched
            fill = 0.0 if cold else max(0.0, min(1.0, left / (until - start))) if until > start else 1.0
    if row.waiting:
        colour = colors["waiting"]
    return text, colour, fill, italic


def line_colour(row, now, cfg):
    """Underline colour: the countdown steps on the cache time left."""
    return age_colour(max(0, row.cache_until - now), cfg["timer"]["countdown_steps"])


def fmt_tok(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{round(n / 1000)}k" if n >= 1000 else str(n)


SPARK_SECS = 1800  # timeline: last 30 min
SPARK_BARS, SPARK_PITCH, SPARK_H = 48, 2, 14  # in the window: 48 thin bars (~38 s each), 2 px apart, 14 px high
HISTORY = {}  # row key -> [(epoch, ctx tokens or None, busy)], in memory only (starts when the board starts)
_GIT = {}  # cwd -> (epoch, "main*"): git is asked once a minute per folder


def record_history(rows, now=None):
    """Remember each row's context size and busy state; forget sessions that are gone."""
    now = now or time.time()
    keys = {tuple(row_key(r)) for r in rows}
    for k in [k for k in HISTORY if k not in keys]:
        del HISTORY[k]
    for r in rows:
        h = HISTORY.setdefault(tuple(row_key(r)), [])
        h.append((now, r.ctx, r.busy))
        while h[0][0] < now - SPARK_SECS:
            h.pop(0)


def spark_values(row, slots, now=None):
    """Context produced (tokens added) per time slot over the last 30 min, oldest first, as 0..1 heights.
    Slots sit on the clock, not on the row, so every row shares the same time axis. Heights are relative to
    the row's own peak, on a square-root scale so small bursts stay visible next to a spike; 0 = nothing added
    (or no history yet)."""
    now = now or time.time()
    step = SPARK_SECS / slots
    cur = int(now // step)
    added = [0] * slots
    prev = None
    for t, c, _ in HISTORY.get(tuple(row_key(row)), []):
        if not c:
            continue
        i = int(t // step) - (cur - slots + 1)
        if prev is not None and c > prev and 0 <= i < slots:
            added[i] += c - prev
        prev = c
    peak = max(added)
    return [(d / peak) ** 0.5 if d else 0 for d in added]


def busy_share(row):
    """'62% busy': share of the history samples (one per refresh) where the session was busy."""
    h = HISTORY.get(tuple(row_key(row)), [])
    return f"{round(100 * sum(b for *_, b in h) / len(h))}% busy" if len(h) >= 6 else ""


def git_branch(cwd, now=None):
    """'main' or 'main*' (uncommitted changes to tracked files); '' outside a repo. Cached for a minute."""
    now = now or time.time()
    if cwd in _GIT and now - _GIT[cwd][0] < 60:
        return _GIT[cwd][1]
    out = ""
    try:
        r = subprocess.run(["git", "-C", cwd, "status", "--porcelain", "-b", "--untracked-files=no"],
                           capture_output=True, text=True, timeout=3, check=False)
        lines = r.stdout.splitlines()
        if r.returncode == 0 and lines:
            out = lines[0][3:].split("...")[0].removeprefix("No commits yet on ") + ("*" if len(lines) > 1 else "")
    except (OSError, subprocess.TimeoutExpired):
        pass
    _GIT[cwd] = (now, out)
    return out


RED_CTX, RED_UP, RED_TURNS = 200_000, 3600, 30  # context tokens / session seconds / turns from which the colour is full red


def fmt_up(row):
    """'up 2h10m': session age ('' if unknown)."""
    return "up " + fmt_age(time.time() - row.started) if row.started else ""


def fmt_ctx(row, percent=True):
    """'156k/475k (33%) ctx' ('' if unknown); without the window and % if percent is False."""
    if not row.ctx:
        return ""
    return (fmt_tok(row.ctx) + (f"/{fmt_tok(row.window)} ({round(100 * row.ctx / row.window)}%)"
            if row.window and percent else "") + " ctx")


def fmt_meta(row, fields=None):
    """'1.3 GB · 7 turns · 156k/475k (33%) ctx': memory (a desktop app: the whole app), turns, context size."""
    f = fields or DEFAULT_CONFIG["fields"]
    mem = fmt_mem(row.pid) if f["memory"] else ""
    if mem and row.kind.endswith("-desktop"):
        mem += " app"
    return " · ".join(p for p in (mem,
                                  f"{row.turns} turns" if row.turns and f["turns"] else "",
                                  fmt_ctx(row, f["percent"]) if f["context"] else "") if p)


PROVIDER_SHORT = {"anthropic": "anth", "openai": "oai", "openrouter": "or", "deepseek": "deep", "google": "goog"}


def fmt_cache(row, now=None):
    """'  cache 12m' (time left), '  cache cold', or '' when unknown."""
    if row.cache_until is None:
        return ""
    left = row.cache_until - (now or time.time())
    return f"  cache {fmt_age(left)}" if left > 0 else "  cache cold"


def fmt_provider(row):
    """Short provider: 'anth', 'or'... from PROVIDER_SHORT, else its first 4 letters ('' if unknown)."""
    p = (row.provider or "").lower()
    return PROVIDER_SHORT.get(p, p[:4])


def fmt_model(row, fields=None):
    """'anth opus-5-5': the short provider then the model, as the pill shows it."""
    f = fields or DEFAULT_CONFIG["fields"]
    return " ".join(p for p in (fmt_provider(row) if f["provider"] and row.model else "", row.model or "") if p)


def fmt_where(row, fields=None):
    """'~/dir · main*': folder and git branch."""
    f = fields or DEFAULT_CONFIG["fields"]
    return " · ".join(p for p in (row.cwd.replace(HOME, "~") if f["folder"] else "",
                                  git_branch(row.cwd) if row.cwd and f["branch"] else "") if p)


LIMITS = f"{HOME}/.cache/overseer/limits.json"  # written by ~/.claude/statusline.sh (see README)
WINDOWS = (("5h", "five_hour", 5 * 3600), ("week", "seven_day", 7 * 86400))
STALE_AFTER = 600  # s: older used-% values are marked "as of Xm ago"
ERROR_FRESH = 1800  # s: an error younger than this puts a warning sign on the row


def fmt_limits(now=None):
    """'5h 42% · week 61% · 78% of the week gone (as of 23m ago)', or '' without data.
    Used % come from the status line's file (can be old); the elapsed share is computed from the clock."""
    now = now or time.time()
    try:
        with open(LIMITS) as f:
            d = json.load(f)
        limits, updated = d["rate_limits"], float(d["updated"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    parts, week_start = [], None
    for label, key, length in WINDOWS:
        w = limits.get(key) or {}
        if "used_percentage" not in w or "resets_at" not in w:
            continue
        over = w["resets_at"] <= now  # window ended: Claude Code stops reporting it, usage restarts from 0
        parts.append(f"{label} {0 if over else round(w['used_percentage'])}%")
        if key == "seven_day":
            week_start = w["resets_at"] - length
            elapsed = max(0, min(100, round(100 * (now - week_start) / length)))
            parts.append(f"{elapsed}% of the week gone")
    if not parts:
        return ""
    text = " · ".join(parts)
    return text + (f" (as of {fmt_age(now - updated)} ago)" if now - updated > STALE_AFTER else "")


def rss_mb(pid):
    """Resident memory of a process in MB, None if unreadable."""
    try:
        with open(f"/proc/{pid}/status") as f:
            m = re.search(r"VmRSS:\s+(\d+) kB", f.read())
        return round(int(m.group(1)) / 1024) if m else None
    except OSError:
        return None


def fmt_mem(pid):
    """'412 MB' or '1.3 GB' ('' if unreadable)."""
    mb = rss_mb(pid)
    return "" if mb is None else f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb} MB"


def recent_error(row, now=None):
    return bool(row.error) and (now or time.time()) - row.error[0] < ERROR_FRESH


def fmt_detail(row, now=None):
    """'waits for: terminal: rm -rf x · 3m05s ago: deepseek failed → fell back to openrouter'."""
    parts = [f"waits for: {row.waiting}" if row.waiting else ""]
    if row.error:
        parts.append(f"{fmt_age((now or time.time()) - row.error[0])} ago: {row.error[1]}")
    return " · ".join(p for p in parts if p)


# ---------------------------------------------------------------- Konsole focus
PACKAGES = {"xdotool": "xdotool", "xprop": "x11-utils", "gdbus": "libglib2.0-bin", "xdg-open": "xdg-utils"}


def missing(*tools):
    """First of `tools` not on PATH, or None."""
    return next((t for t in tools if shutil.which(t) is None), None)


def needs(tool):
    return f"needs {tool} (sudo apt install {PACKAGES[tool]})"


def wayland():
    return bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE") == "wayland"


X11_SOCKETS = ("/tmp/.X11-unix", os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", ".X11-unix"))
XWAYLAND_MARK = "OVERSEER_XWAYLAND"  # set once the GUI runs on GDK's X11 backend: no second re-exec
FOCUS_SERVICES = ("io.github.aiverflow.OverseerFocus",  # the extension, reverse-DNS since version 2
                  "org.overseer.Focus")  # the name its first version owned
FOCUS_PATH = "/org/overseer/Focus"
EXT_UUIDS = ("overseer-focus@aiverflow.github.io",
             "overseer-focus@theo")  # its first name: an install made before the rename still counts
EXT_DIRS = tuple(f"{base}/{uuid}" for uuid in EXT_UUIDS
                 for base in (os.path.expanduser("~/.local/share/gnome-shell/extensions"),
                              "/usr/share/gnome-shell/extensions"))
# Statuses are short (the title bar shows ~22 characters); the long sentence is the GUI tooltip.
STATUS_HELP = {
    "needs GNOME extension": "A click on a window that runs on Wayland needs the Overseer Focus GNOME "
                             "extension: copy gnome-extension/ to ~/.local/share/gnome-shell/extensions/"
                             "overseer-focus@aiverflow.github.io and enable it (see the README).",
    "extension: log out": "The Overseer Focus extension is installed, but GNOME loads an extension only "
                          "when the session starts: log out and back in.",
    "needs kdotool": "A click on KDE Wayland needs kdotool: sudo apt install kdotool.",
    "no focus helper": "No known way to raise a window on this desktop: see the Wayland section of the README.",
    "needs kitty": "The session runs in kitty, but the kitty binary is not on PATH: a click cannot select its tab.",
    "needs kitty r-c": "The session runs in kitty, but kitty was started without remote control: put "
                       "\"allow_remote_control socket-only\" and \"listen_on unix:/tmp/kitty-{kitty_pid}\" "
                       "in ~/.config/kitty/kitty.conf, then restart kitty.",
    "kitty window gone": "kitty no longer lists the window of this session: its tab was closed or moved.",
    "window only, no tab": "This session runs in GNOME Terminal, whose tab could not be found: the mark in "
                           "its title never showed, and the accessibility bus (AT-SPI) could not select it. "
                           "The click raised the window only. Run the session in tmux or herdr for a click that "
                           "always lands on the right pane.",
    "tab selected, no raise": "The tab was selected, but the window could not be brought to the front: see the "
                              "Wayland section of the README (a Shell extension, kdotool, swaymsg or hyprctl "
                              "is needed for that).",
    # Digits are normalised to N when looked up: the real text carries the window numbers.
    "ok (win N/N)": "That process runs several windows. The board found the one showing this session by "
                    "marking its tab's title for an instant (the title is restored), or, when the tab sits "
                    "behind another one, raised the window learned for it. Right-click the row to name "
                    "another one.",
    "win N/N, no tab": "The window came to the front, but the tab did not change: the session's tab sits "
                       "behind another tab of its window, and the accessibility bus (AT-SPI) could not select "
                       "it. Run the session in tmux or herdr, or right-click the row to name its window.",
}


def x11_display():
    """The X display this session can reach (XWayland counts), or None when there is no X server."""
    m = re.search(r":(\d+)", os.environ.get("DISPLAY", ""))
    if not m or not any(os.path.exists(f"{d}/X{m.group(1)}") for d in X11_SOCKETS):
        return None
    return os.environ["DISPLAY"]


def compositor():
    """Which desktop to ask for a window raise: 'sway', 'hyprland', 'gnome', 'kde', or ''."""
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if os.environ.get("SWAYSOCK"):
        return "sway"
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return "hyprland"
    if "gnome" in desktop or "unity" in desktop:
        return "gnome"
    return "kde" if "kde" in desktop or "plasma" in desktop else ""


def display_is_x11(name):
    """A Gdk display name: ':0', ':1'… on X11 (XWayland included), 'wayland-0' on Wayland."""
    return bool(name) and not name.startswith("wayland")


def use_xwayland():
    """Under Wayland, re-exec on GDK's X11 backend, then return only if there is nothing to do.

    Wayland has no client-side keep-above: a native Wayland window cannot ask to stay on top, and GNOME
    ignores the request. An X11 window keeps _NET_WM_STATE_ABOVE, which mutter, KWin and sway all honour —
    so the board stays above its windows, which is the whole point of it."""
    if not wayland() or os.environ.get(XWAYLAND_MARK) or "GDK_BACKEND" in os.environ:
        # A GDK_BACKEND set by the user (or by "GDK_BACKEND=wayland python3 overseer.py") is their call:
        # it is never overridden here, the board just says it cannot stay on top.
        return
    if os.environ.get("OVERSEER_BACKEND") == "wayland" or not x11_display():
        return  # no XWayland (or the user asked for Wayland): the board runs, but drops behind
    env = dict(os.environ, GDK_BACKEND="x11", **{XWAYLAND_MARK: "1"})
    try:
        os.execve(sys.executable, [sys.executable, *sys.argv], env)
    except OSError:
        pass  # no X server answered after all: stay on Wayland rather than die at start-up


def gdbus(service, path, method, *args):
    # `--` ends the options, and it is not cosmetic: without it gdbus drops an empty argument (the empty
    # window hint of every non-kitty raise) and answers "Usage:" — so no window was ever raised on Wayland.
    r = subprocess.run(["gdbus", "call", "--session", "--dest", service,
                        "--object-path", path, "--method", method, "--", *args],
                       capture_output=True, text=True, timeout=5, check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def gdbus_int(out):
    """The integer a gdbus call answered, or None.

    gdbus prints the D-Bus type in front of a 32- or 64-bit integer — `(uint32 2,)`, `(int64 1234,)` —
    so the digits do not follow the parenthesis. Reading them strictly is what once made a version-2
    extension answer version 0: its window list was asked for behind a version that looked too old."""
    m = re.search(r"\(\s*(?:u?int(?:32|64)\s+)?(-?\d+),?\s*\)", out or "")
    return int(m.group(1)) if m else None


def dbus_has(service):
    """True if a session D-Bus name has an owner (the extension is installed and enabled)."""
    return (gdbus("org.freedesktop.DBus", "/org/freedesktop/DBus",
                  "org.freedesktop.DBus.NameHasOwner", service) or "").strip() == "(true,)"


def focus_service():
    """The extension's bus name, or "" when none is answering.

    The extension owns two: the reverse-DNS name it has had since version 2, and the original one, so a
    board and an extension installed at different times still find each other."""
    return next((name for name in FOCUS_SERVICES if dbus_has(name)), "")


def extension_api(service):
    """The extension's API version: 2 and up know the window arguments and ListWindows, 1 knows one pid.

    An extension from before the version method answers nothing, which is version 0 here — that is what
    keeps a click working on an install that has not been reloaded yet."""
    out = gdbus(service, FOCUS_PATH, "org.overseer.Focus1.Version")
    api = gdbus_int(out)
    return 0 if api is None else api


def nodes(service, path, pattern=r"node (\d+)"):
    r = subprocess.run(["gdbus", "introspect", "--session", "--dest", service,
                        "--object-path", path], capture_output=True, text=True, timeout=5, check=False)
    return re.findall(pattern, r.stdout)


def ancestors(pid):
    seen = []
    while pid > 1 and pid not in seen:
        seen.append(pid)
        st = proc_stat(pid)
        if not st:
            break
        pid = st[0]
    return seen


def environ(pid):
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            return dict(x.split(b"=", 1) for x in f.read().split(b"\0") if b"=" in x)
    except OSError:
        return {}


def terminal_without_tabs(pid):
    """True when `pid` runs in GNOME Terminal, the one common terminal that cannot be asked for its tab.

    It keeps every tab inside a single window; its D-Bus switches a tab by index, and a session carries no
    index (only GNOME_TERMINAL_SCREEN), so a click can raise the window and never pick the tab."""
    return b"GNOME_TERMINAL_SCREEN" in environ(pid)


def session_pid(service, sid):
    """Pid of the shell running in Konsole session `sid`."""
    return gdbus_int(gdbus(service, f"/Sessions/{sid}", "org.kde.konsole.Session.processId"))


def session_list(service, wid):
    return re.findall(r"'(\d+)'", gdbus(service, f"/Windows/{wid}",
                                        "org.kde.konsole.Window.sessionList") or "")


def konsole_tab(pid):
    """(service, session id) of the Konsole tab whose shell is an ancestor of `pid`."""
    chain = set(ancestors(pid))
    # Fast path: env inherited from the tab shell. Session ids survive tab moves.
    env = environ(pid)
    if b"KONSOLE_DBUS_SESSION" in env and b"KONSOLE_DBUS_SERVICE" in env:
        service = env[b"KONSOLE_DBUS_SERVICE"].decode()
        sid = env[b"KONSOLE_DBUS_SESSION"].decode().rsplit("/", 1)[-1]
        if "/" in env[b"KONSOLE_DBUS_SESSION"].decode() and session_pid(service, sid) in chain:
            return service, sid
    names = gdbus("org.freedesktop.DBus", "/org/freedesktop/DBus",
                  "org.freedesktop.DBus.ListNames") or ""
    for service in sorted(set(re.findall(r"org\.kde\.konsole-\d+", names))):
        for sid in nodes(service, "/Sessions"):
            if session_pid(service, sid) in chain:
                return service, sid
    return None


def konsole_x_windows(service):
    """Ids of the WM-managed X windows owned by the Konsole process behind `service`."""
    if missing("xdotool", "xprop"):  # focus_konsole reports the missing tool
        return set()
    try:
        pid = gdbus_int(gdbus("org.freedesktop.DBus", "/org/freedesktop/DBus",
                              "org.freedesktop.DBus.GetConnectionUnixProcessID", service))
        if pid is None:
            return set()
        out = subprocess.run(["xdotool", "search", "--pid", str(pid)],
                             capture_output=True, text=True, timeout=5, check=False).stdout.split()
        root = subprocess.run(["xprop", "-root", "_NET_CLIENT_LIST"],
                              capture_output=True, text=True, timeout=5, check=False).stdout
        managed = {str(int(h, 16)) for h in re.findall(r"0x[0-9a-f]+", root)}
        return {x for x in out if x in managed}
    except (OSError, subprocess.SubprocessError):
        return set()


def konsole_xids(service):
    """{Konsole window id: X window id}. D-Bus has no direct link between the two."""
    live = set()
    for mw in nodes(service, "/konsole", r"node (MainWindow_\d+)"):
        wid = gdbus_int(gdbus(service, f"/konsole/{mw}", "org.kde.KMainWindow.winId"))
        if wid is not None:
            live.add(str(wid))
    live |= konsole_x_windows(service)  # Konsole exports a D-Bus object for only some of its windows
    found = {}
    wids = nodes(service, "/Windows")
    sessions = {wid: [environ(session_pid(service, sid) or 0) for sid in session_list(service, wid)]
                for wid in wids}
    # A shell's env names the window it was born in and that window's X id, wherever the tab is now.
    for envs in sessions.values():
        for env in envs:
            xid, birth = env.get(b"WINDOWID", b"").decode(), env.get(b"KONSOLE_DBUS_WINDOW", b"").decode()
            if xid in live and birth.startswith("/Windows/") and birth[9:] in wids:
                found.setdefault(birth[9:], xid)
    # No birth window in the env: WINDOWID is trusted only if all tabs of the window agree on it.
    for wid, envs in sessions.items():
        xids = {env.get(b"WINDOWID", b"").decode() for env in envs}
        if wid not in found and len(xids) == 1 and xids <= live and not xids & set(found.values()):
            found[wid] = xids.pop()
    rest_w = [w for w in wids if w not in found]
    rest_x = live - set(found.values())
    if len(rest_w) == 1 and len(rest_x) == 1:  # a window holding only moved tabs
        found[rest_w[0]] = rest_x.pop()
    return found


def focus_konsole(pid):
    """Select the Konsole tab owning `pid` and raise its window. Returns a status string."""
    try:
        if missing("gdbus"):
            return needs("gdbus")
        tab = konsole_tab(pid)
        if not tab:
            return "not in Konsole"
        service, sid = tab
        wid = next((w for w in nodes(service, "/Windows") if sid in session_list(service, w)), None)
        if not wid:
            return "tab not found"
        gdbus(service, f"/Windows/{wid}", "org.kde.konsole.Window.setCurrentSession", sid)
        display = environ(pid).get(b"DISPLAY", b"").decode()
        if not wayland() and display and display != os.environ.get("DISPLAY"):
            return f"tab selected, but Konsole is on another display ({display})"
        # With several Konsole windows, only the D-Bus window id leads to the right one.
        xid = konsole_xids(service).get(wid) if not missing("xdotool", "xprop") else None
        if xid:
            subprocess.run(["xdotool", "windowactivate", xid], timeout=5, check=False)
            return "ok"
        raised = raise_window(pid)  # Wayland: the desktop raises the window, when it can
        return "ok" if raised.status.startswith("ok") else f"tab selected ({raised.status})"
    except (OSError, subprocess.SubprocessError) as e:
        return f"error: {e}"


def tmux(socket, *args):
    r = subprocess.run(["tmux", "-S", socket, *args], capture_output=True, text=True, timeout=5, check=False)
    return r.stdout.splitlines() if r.returncode == 0 else []


def tmux_where(pid):
    """Where `pid` sits in tmux, without selecting anything: (socket, pane id, client pid, status).
    None outside tmux; `status` names what is missing, and the client is then None."""
    tm = environ(pid).get(b"TMUX")  # "socket,server_pid,session"
    if not tm:
        return None
    socket = tm.decode().split(",")[0]
    chain = set(ancestors(pid))
    for line in tmux(socket, "list-panes", "-a", "-F", "#{pane_pid}\t#{pane_id}\t#{session_name}"):
        pane_pid, pane, session = line.split("\t", 2)
        if int(pane_pid) in chain:
            break
    else:
        return socket, None, None, "tmux pane not found"
    clients = [c.split("\t", 2) for c in
               tmux(socket, "list-clients", "-F", "#{client_activity}\t#{client_pid}\t#{client_session}")]
    clients = sorted((c for c in clients if c[2] == session), reverse=True)  # most recent first
    if not clients:
        return socket, pane, None, f"tmux session '{session}' not attached"
    return socket, pane, int(clients[0][1]), None


def focus_tmux(pid):
    """If `pid` runs in a tmux pane: select that pane and return the attached client's pid.
    Returns (client_pid or None, status)."""
    where = tmux_where(pid)
    if where is None:
        return pid, None
    socket, pane, client, status = where
    if status:
        return None, status
    tmux(socket, "select-window", "-t", pane)
    tmux(socket, "select-pane", "-t", pane)
    return client, None


def herdr_client_pid():
    """Pid of a running herdr client (the terminal UI), not its background server."""
    out = subprocess.run(["pgrep", "-x", "herdr", "-a"], capture_output=True, text=True, timeout=5, check=False).stdout
    for line in out.splitlines():
        pid, _, cmd = line.partition(" ")
        if "server" not in cmd.split():
            return int(pid)
    return None


def focus_herdr(pid):
    """If `pid` runs in a herdr pane: select that pane/tab/workspace and return the herdr client's pid.
    Returns (client_pid or None, status)."""
    env = environ(pid)
    pane = env.get(b"HERDR_PANE_ID")
    if not pane:
        return pid, None
    herdr = shutil.which("herdr")
    if not herdr:  # fall back to the pane's own binary, only if it is a file we own
        cand = env.get(b"HERDR_BIN_PATH", b"").decode()
        if cand and os.path.isabs(cand) and os.path.isfile(cand) and os.stat(cand).st_uid == os.getuid():
            herdr = cand
    if not herdr:
        return None, "herdr not found"
    r = subprocess.run([herdr, "agent", "focus", pane.decode()], capture_output=True, text=True, timeout=5, check=False)
    if r.returncode:
        return None, f"herdr focus failed: {(r.stderr or r.stdout).strip()[:80]}"
    client = herdr_client_pid()
    return (client, None) if client else (None, "herdr not attached")


def kitty_ls(kitty, listen):
    """kitty's tree — its OS windows in creation order, each with its tabs and the windows in them."""
    try:
        r = subprocess.run([kitty, "@", "--to", listen, "ls"], capture_output=True, text=True,
                           timeout=5, check=False)
        return json.loads(r.stdout) if r.returncode == 0 else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def kitty_window(tree, wid, chain):
    """(ordinal, title) of the OS window holding the kitty window `wid`, or a pid of `chain`; else None.

    kitty numbers its OS windows in creation order and so does the compositor, so the ordinal itself
    names the window to raise — one kitty process owns every one of its OS windows, one pid."""
    os_windows = sorted(tree, key=lambda w: w.get("id") or 0)

    def find(test):
        for ordinal, os_window in enumerate(os_windows):
            for tab in os_window.get("tabs") or []:
                for win in tab.get("windows") or []:
                    if test(win):
                        return ordinal, tab.get("title") or ""
        return None

    def pids(win):
        return {win.get("pid")} | {p.get("pid") for p in win.get("foreground_processes") or []}

    return find(lambda w: wid and str(w.get("id")) == wid) or find(lambda w: pids(w) & set(chain))


def focus_kitty(pid):
    """Select the kitty tab showing `pid`. Returns (kitty pid, status, ordinal, hint): status is None when
    `pid` is not in kitty, and (ordinal, hint) name the OS window that holds the tab, for the raise."""
    env = environ(pid)
    wid = env.get(b"KITTY_WINDOW_ID", b"").decode()
    if not wid:
        return pid, None, -1, ""
    kitty_pid = int(env.get(b"KITTY_PID", b"0") or 0) or pid
    kitty = shutil.which("kitty")
    if not kitty:
        return kitty_pid, "needs kitty", -1, ""
    listen = env.get(b"KITTY_LISTEN_ON", b"").decode()
    if not listen:  # kitty without allow_remote_control + listen_on: no way in
        return kitty_pid, "needs kitty r-c", -1, ""
    try:
        # Every OS window of one kitty process shares its pid, so the raise has to name the window:
        # `focus-window` switches the tab but cannot bring another OS window of the same process up.
        ordinal, hint = kitty_window(kitty_ls(kitty, listen), wid, ancestors(pid)) or (-1, "")
        # The inherited window id names the tab; the pids cover a session moved to another tab since.
        for match in (f"id:{wid}", *(f"pid:{p}" for p in ancestors(pid))):
            r = subprocess.run([kitty, "@", "--to", listen, "focus-window", "--match", match],
                               capture_output=True, text=True, timeout=5, check=False)
            if r.returncode == 0:
                return kitty_pid, "ok (kitty tab)", ordinal, hint
    except (OSError, subprocess.SubprocessError) as e:
        return kitty_pid, f"error: {e}", -1, ""
    return kitty_pid, "kitty window gone", -1, ""


def x_windows(pid):
    """X ids of the windows the WM manages (minimized ones included) that `pid` owns, in the order xdotool
    gives them. Only X11 and XWayland windows have one: a native Wayland window is invisible to X."""
    if not x11_display() or missing("xprop", "xdotool"):
        return []
    try:
        # Managed only: Electron also owns hidden helper windows.
        out = subprocess.run(["xprop", "-root", "_NET_CLIENT_LIST"],
                             capture_output=True, text=True, timeout=5, check=False).stdout
        managed = {str(int(h, 16)) for h in re.findall(r"0x[0-9a-f]+", out)}
        found = subprocess.run(["xdotool", "search", "--pid", str(pid)], capture_output=True, text=True,
                               timeout=5, check=False).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return []
    return [xid for xid in found if xid in managed]


def x_window(chain):
    """X id of the first managed window owned by a pid of `chain`, or None."""
    for p in chain:
        if found := x_windows(p):
            return found[0]
    return None


def extension_installed():
    """True if the Overseer Focus extension is on disk (GNOME scans that folder only when the session starts)."""
    return any(os.path.isdir(d) for d in EXT_DIRS)


def activate_by_pid(pid, hint="", ordinal=-1, service=None):
    """Ask the GNOME extension for one window of `pid`. Returns (activated, index, windows) among the
    windows that process owns.

    The window arguments came after the first extension, and that first extension had no version method
    either, so a version number cannot tell whether they are understood: they are tried, and the call
    with one pid — the only one an older extension knows — answers the fallback."""
    service = service or focus_service()
    out = gdbus(service, FOCUS_PATH, "org.overseer.Focus1.ActivateByPid", str(pid), hint, str(ordinal))
    if out is None:
        out = gdbus(service, FOCUS_PATH, "org.overseer.Focus1.ActivateByPid", str(pid)) or ""
        return out.startswith("(true"), 0, 1
    m = re.match(r"\((true|false), (-?\d+), (\d+)\)", out)
    return ((m.group(1) == "true", int(m.group(2)), int(m.group(3))) if m
            else (out.startswith("(true"), 0, 1))


def list_windows(pid, service=None):
    """How many windows `pid` owns, and their titles, in the order the ordinal names them.

    None when the extension cannot answer — too old, or not there: the caller then offers no window menu
    and the click keeps using what it learned before."""
    service = service or focus_service()
    if not service or extension_api(service) < 2:
        return None
    out = gdbus(service, FOCUS_PATH, "org.overseer.Focus1.ListWindows", str(pid)) or ""
    m = re.match(r"\((\d+), (?:@as )?\[(.*)\]\)$", out.strip())
    if not m:
        return None
    titles = re.findall(r"'((?:[^'\\]|\\.)*)'", m.group(2))
    return int(m.group(1)), titles


class Raise:
    """What a raise did: the status the title bar shows, and which window of how many it landed on.

    The window numbers are worth carrying because the GUI remembers them per terminal tab; a raise that names
    no window (an X11 window, a process with a single one, a failure) answers -1/0 and the status alone
    says what happened. This used to be a module-level dict filled by the raise and read by the GUI, which
    made every test reset it and hid the data flow."""

    def __init__(self, status, index=-1, count=0):
        self.status, self.index, self.count = status, index, count

    def __str__(self):
        return self.status  # what --focus prints and the title bar shows

    def __repr__(self):
        return f"Raise({self.status!r}, {self.index}, {self.count})"


def raise_wayland(chain, hint="", ordinal=-1):
    """Raise the window of one of `chain`'s pids through the desktop's own tool. Returns a `Raise`.

    Wayland gives a client no way to raise another client's window, on purpose. What is left is the
    desktop's privileged side: a Shell extension (GNOME), or a tool that talks to the compositor
    (kdotool on KDE, swaymsg on sway, hyprctl on Hyprland)."""
    where = compositor()
    try:
        if where == "gnome":
            service = focus_service()
            if not service:
                return Raise("extension: log out" if extension_installed() else "needs GNOME extension")
            for pid in chain:
                ok, index, count = activate_by_pid(pid, hint, ordinal, service)
                if ok:
                    status = "ok (app window)" if count < 2 else f"ok (win {index + 1}/{count})"
                    return Raise(status, index, count)
            return Raise("no window found")
        if where == "kde":
            if not shutil.which("kdotool"):
                return Raise("needs kdotool")
            for pid in chain:
                r = subprocess.run(["kdotool", "windowactivate", "--pid", str(pid)],
                                   capture_output=True, text=True, timeout=5, check=False)
                if r.returncode == 0 and r.stdout.strip():
                    return Raise("ok (app window)")
            return Raise("no window found")
        if where == "sway":
            for pid in chain:
                r = subprocess.run(["swaymsg", f"[pid={pid}] focus"],
                                   capture_output=True, text=True, timeout=5, check=False)
                if r.returncode == 0 and "true" in r.stdout:
                    return Raise("ok (app window)")
            return Raise("no window found")
        if where == "hyprland":
            for pid in chain:
                r = subprocess.run(["hyprctl", "dispatch", "focuswindow", f"pid:{pid}"],
                                   capture_output=True, text=True, timeout=5, check=False)
                if r.returncode == 0 and "ok" in r.stdout:
                    return Raise("ok (app window)")
            return Raise("no window found")
    except (OSError, subprocess.SubprocessError) as e:
        return Raise(f"error: {e}")
    return Raise("no focus helper")


def raise_window(pid, hint="", ordinal=-1):
    """Bring the window of `pid` or one of its ancestors to the front. Returns a `Raise`.

    `hint` and `ordinal` name which window to pick when one process owns several (see gnome-extension/):
    they reach the compositor helper only, X11 needs no help since xdotool activates one exact window."""
    chain = ancestors(pid)
    if xid := x_window(chain):
        subprocess.run(["xdotool", "windowactivate", xid], timeout=5, check=False)
        return Raise("ok (app window)")
    if not wayland():
        return Raise(needs(m) if (m := missing("xprop", "xdotool")) else "no window found")
    return raise_wayland(chain, hint, ordinal)


def open_url(url, app=None):
    """Hand a deep link to the desktop app (it raises its window and opens the target). Returns a status string.
    `app`: pid of an app that registers no handler for its links (Hermes on Linux): its own binary is started
    again with the link, and that second launch hands the link to the running app, then exits."""
    if app:
        try:
            with open(f"/proc/{app}/cmdline", "rb") as f:
                cmd = [os.fsdecode(a) for a in f.read().split(b"\0") if a]
            cmd[0] = os.readlink(f"/proc/{app}/exe")
        except (OSError, IndexError):
            return "app gone"
    elif m := missing("xdg-open"):
        return needs(m)
    else:
        cmd = ["xdg-open"]
    try:
        subprocess.run(cmd + [url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
        return "ok (opened in app)"
    except (OSError, subprocess.SubprocessError) as e:
        return f"error: {e}"


def window_only(raised):
    """What a raise of a tab-less terminal really did: "ok (app window)" or "ok (win 2/2)" → a status."""
    m = re.match(r"^ok \((?:win (\d+/\d+)|app window)\)$", raised or "")
    return f"win {m.group(1)}, no tab" if m and m.group(1) else "window only, no tab"


class Found:
    """Where a session lives: the process whose window to raise, what a terminal already did, and the
    window that terminal named.

    `status` is empty while no terminal has answered: they are nested — a herdr pane runs in a tmux pane,
    inside a kitty tab — so each one looks before the next, and the first that switches something ends
    the walk. `needs_raise` is the one step a terminal can leave undone: kitty switches its tab but
    cannot bring one of its own OS windows forward."""

    def __init__(self, pid, status=None, hint="", ordinal=-1, needs_raise=False):
        self.pid, self.status, self.hint, self.ordinal = pid, status, hint, ordinal
        self.needs_raise = needs_raise


def terminal_of(pid, window_ordinal=-1):
    """The tab a session lives in, from the outermost terminal inwards: herdr, tmux, kitty, Konsole.

    A registry of independent selectors would misdescribe this: the order is a nesting (a herdr pane is
    also a tmux pane and a kitty tab), so the walk is a chain, and it is written as one."""
    found = Found(pid, ordinal=window_ordinal)
    found.pid, found.status = focus_herdr(found.pid)
    if found.pid and not found.status:
        found.pid, found.status = focus_tmux(found.pid)
    if not found.status:
        found.pid, found.status, ordinal, hint = focus_kitty(found.pid)
        if found.status:  # kitty answered and named its OS window; raising it is our job either way
            found.hint, found.ordinal = hint, ordinal
            found.needs_raise = True
        else:  # not in kitty: the window the GUI named is the one to raise
            found.ordinal = window_ordinal
    if not found.status:
        status = focus_konsole(found.pid)  # Konsole raises its own window once it switched the tab
        found.status = "" if status == "not in Konsole" else status
    return found


TITLE_PUSH, TITLE_POP = b"\033[22;2t", b"\033[23;2t"  # XTWINOPS: save / restore the window title
# Terminals built on VTE, which keeps a title stack: only these are probed. A terminal without one would
# keep the mark as its title. Names as /proc/<pid>/comm gives them (15 characters at most).
VTE_TERMINALS = {"gnome-terminal-", "kgx", "tilix", "xfce4-terminal", "mate-terminal", "terminator"}


def probes_titles(owner):
    """True if the window owner `owner` is a terminal whose title can be marked and restored."""
    try:
        with open(f"/proc/{owner}/comm") as f:
            return f.read().strip() in VTE_TERMINALS
    except OSError:
        return False


def tty_of(pid):
    """The terminal `pid` talks to (/dev/pts/N), when it is ours to write to; else None."""
    for fd in (0, 1, 2):
        try:
            path = os.readlink(f"/proc/{pid}/fd/{fd}")
            if path.startswith("/dev/pts/") and os.stat(path).st_uid == os.getuid():
                return path
        except OSError:
            continue
    return None


def page_tab_lists(app_pid):
    """The tab bars of the application `app_pid`, from the accessibility bus (AT-SPI): every GTK
    terminal publishes its windows and their tabs there, background tabs included, each named after its
    title. [] when AT-SPI is not there."""
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except (ImportError, ValueError):
        return []
    found = []

    def walk(node, depth):
        if node.get_role() == Atspi.Role.PAGE_TAB_LIST:
            found.append(node)
        elif depth < 8:  # frame > box > notebook: a tab bar sits a few levels down
            for k in range(node.get_child_count()):
                if child := node.get_child_at_index(k):
                    walk(child, depth + 1)
    try:
        desktop = Atspi.get_desktop(0)
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app and app.get_process_id() == app_pid:
                walk(app, 0)
    except Exception:  # noqa: BLE001  # GLib errors of a bus that went away: no tab bars
        return []
    return found


def select_marked_tab(app_pid, mark, tab_lists=None):
    """Bring the tab titled `mark` to the front of its window, when it sits behind another one. True
    when a tab was switched.

    A background tab lends its window no title, so the mark could not be seen; but its own title does
    carry it, and the accessibility bus selects a tab like a click on it. This is also what switches
    GNOME Terminal to the right tab: it has no other way in."""
    try:
        for tabs in (tab_lists or page_tab_lists)(app_pid):
            for k in range(tabs.get_child_count()):
                tab = tabs.get_child_at_index(k)
                if tab and mark in (tab.get_name() or "") and not tabs.is_child_selected(k):
                    return bool(tabs.select_child(k))
    except Exception:  # noqa: BLE001
        return False
    return False


def marked(tty, look, timeout=0.6, select=None):
    """What `look(mark)` finds while the terminal `tty` bears a unique mark as its title, else None.

    Nothing outside GNOME Terminal says which of its windows holds a tab, but a window carries the title
    of the tab it shows. So the tab's title is saved on the terminal's own title stack, replaced by a mark
    no other window carries, `look` is asked until it finds the window bearing it, and the title is
    restored from the stack: the user sees nothing, the tab keeps its title. A tab in the background of
    its window does not lend that window its title: `select(mark)` then brings it to the front (see
    `select_marked_tab`), and its window bears the mark. When nothing does, the click falls back on
    what it knew before."""
    mark = f"overseer-{os.getpid()}-{time.monotonic_ns()}"
    try:
        fd = os.open(tty, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        os.write(fd, TITLE_PUSH + f"\033]2;{mark}\007".encode())
        start = time.monotonic()
        switched = False
        while True:
            found = look(mark)
            if found is not None:
                return found
            if time.monotonic() > start + timeout:
                return None
            # A front tab's title reaches its window within a few tens of ms: past that, the tab may be
            # in the background of its window, and is brought forward.
            if select and not switched and time.monotonic() > start + 0.1:
                switched = select(mark)
            time.sleep(0.03)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        try:
            os.write(fd, TITLE_POP)
        except OSError:
            pass
        os.close(fd)


def probe_window(owner, tty, timeout=0.6, windows=None):
    """Which window of `owner` shows the terminal `tty`: (index, count), else None. Asked, not guessed:
    see `marked`. Wayland: the windows come from the Shell extension, `windows(owner)` (`list_windows`)."""
    windows = windows or list_windows
    listed = windows(owner)
    if not listed or not listed[0]:  # the extension cannot list them: nothing to ask
        return None

    def look(mark):
        listed = windows(owner)
        hit = [i for i, title in enumerate(listed[1] if listed else []) if mark in title]
        return (hit[0], listed[0]) if len(hit) == 1 else None
    # Even with one window: its tab may be behind another, and is switched on the way.
    return marked(tty, look, timeout, select=lambda mark: select_marked_tab(owner, mark))


def probe_x_window(owner, tty, timeout=0.6):
    """The X id of the window of `owner` that shows the terminal `tty`, else None: see `marked`. X11:
    xdotool lists the windows by pid and by title. Raising "the window of gnome-terminal-server" took
    the first of them, whichever window held the session."""
    if not x_windows(owner):
        return None

    def look(mark):
        mine = set(x_windows(owner))
        out = subprocess.run(["xdotool", "search", "--name", mark], capture_output=True, text=True,
                             timeout=5, check=False).stdout.split()
        hit = [x for x in out if x in mine]
        return hit[0] if len(hit) == 1 else None
    return marked(tty, look, timeout, select=lambda mark: select_marked_tab(owner, mark))


TITLE_SEPARATORS = re.compile(r" [-—–] ")  # VS Code's default ${separator}, and the dashes forks use


def folder_window(titles, cwd):
    """Index of the one window in `titles` named after a folder holding `cwd`, the deepest such folder
    first, else None.

    An editor (VS Code and its forks) owns all its windows in one process, and its terminal's title never
    reaches the window's. But each window is titled after the folder it opened, "file - folder - Visual
    Studio Code": the session's folder, or the first parent folder that names exactly one window, says
    which. Two windows of one folder, or a title that hides the folder, give None."""
    parts = [set(TITLE_SEPARATORS.split(t or "")) for t in titles]
    path = os.path.normpath(cwd or "/")
    while path not in ("/", ""):
        hit = [i for i, segs in enumerate(parts) if os.path.basename(path) in segs]
        if len(hit) == 1:
            return hit[0]
        path = os.path.dirname(path)
    return None


def editor_window(pid, chain):
    """For a session in the integrated terminal of VS Code or a fork (TERM_PROGRAM=vscode): the window
    of its folder, raised. A `Raise`, or None when no window could be told apart (`folder_window`)."""
    if environ(pid).get(b"TERM_PROGRAM") != b"vscode":
        return None
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None
    if not wayland():  # X11: the windows by their ids, each read for its title
        for p in chain:
            if xids := x_windows(p):
                titles = [subprocess.run(["xdotool", "getwindowname", x], capture_output=True, text=True,
                                         timeout=5, check=False).stdout.strip() for x in xids]
                i = folder_window(titles, cwd) if len(xids) > 1 else None
                if i is None:
                    return None
                subprocess.run(["xdotool", "windowactivate", xids[i]], timeout=5, check=False)
                return Raise("ok (app window)")
        return None
    for p in chain:  # Wayland: the Shell extension lists the windows of the process that owns them
        listed = list_windows(p)
        if listed and listed[0]:
            i = folder_window(listed[1], cwd) if listed[0] > 1 else None
            if i is None:
                return None
            ok, index, count = activate_by_pid(p, "", i)
            return Raise(f"ok (win {index + 1}/{count})", index, count) if ok else None
    return None


def focus_session(pid, window_ordinal=-1, probe=True):
    """Focus the terminal showing `pid` (herdr pane, tmux pane, kitty tab, Konsole tab), else its app window.
    Returns a `Raise`. `window_ordinal` names the window of a terminal that owns several (the GUI gives the
    one it learned for the session's tab); -1 lets the desktop helper choose. On Wayland the window is
    first asked of the terminal itself (`probe_window`): that answer wins over what was learned, unless
    `probe` is False — the user named the window in the menu."""
    try:
        found = terminal_of(pid, window_ordinal)
        if found.needs_raise:
            raised = raise_window(found.pid, found.hint, found.ordinal)
            if not found.status.startswith("ok"):  # the tab did not switch: the window still comes up
                return Raise(found.status)
            # The tab is kitty's news; the window numbers come from the raise, for the GUI to keep.
            return (Raise(found.status, raised.index, raised.count) if raised.status.startswith("ok")
                    else Raise("tab selected, no raise"))
        if found.status:
            return Raise(found.status)  # the terminal switched its own tab and nothing is left to raise
        ordinal, shown = found.ordinal, None
        # An editor's windows are told apart by the folder in their titles.
        if probe and (raised := editor_window(found.pid, ancestors(found.pid))):
            return raised
        # A terminal that owns several windows is asked which one shows the tab (`marked`).
        if probe and (tty := tty_of(found.pid)) and probes_titles(owner := window_pid(found.pid)):
            if not wayland():  # X11: the window that bears the mark is raised by its id
                if xid := probe_x_window(owner, tty):
                    subprocess.run(["xdotool", "windowactivate", xid], timeout=5, check=False)
                    return Raise("ok (app window)")  # it bore the tab's title: the tab is in front
            elif shown := probe_window(owner, tty):
                ordinal = shown[0]
        raised = raise_window(found.pid, "", ordinal)
        if shown and raised.status.startswith("ok"):
            # The window bore the tab's title: that tab is the one in front, so the tab is right too.
            return raised
        if raised.status.startswith("ok") and terminal_without_tabs(found.pid):
            # the window came up, the tab did not change: do not claim it did
            return Raise(window_only(raised.status), raised.index, raised.count)
        return raised
    except (OSError, subprocess.SubprocessError) as e:
        return Raise(f"error: {e}")


def window_pid(pid, table=None):
    """The process that owns the window a session runs in: its first ancestor that no longer shares the
    session's terminal. Every GNOME Terminal window belongs to `gnome-terminal-server`, not to the shell
    or the session running inside it, so sessions in different windows still share that one pid.

    `table` lets a caller that asks about many sessions read the process table once: it is a scan of
    /proc per call otherwise, and a click on a board of ten sessions asked ten times."""
    table = procs() if table is None else table
    tty = table.get(pid, (0, 0, 0, b"", b""))[1]
    for p in ancestors(pid)[1:]:
        if table.get(p, (0, -1))[1] != tty:
            return p
    return pid


def shown_by(pid):
    """The process whose terminal tab shows the session `pid`: the herdr client for a herdr pane, the
    tmux client attached to a tmux pane's session, else `pid` itself. None when a multiplexer has no
    client showing it. The walk of `terminal_of`, reading only: nothing is selected."""
    if environ(pid).get(b"HERDR_PANE_ID"):
        pid = herdr_client_pid()
        if not pid:
            return None
    where = tmux_where(pid)
    return pid if where is None else where[2]


def tab_of(pid, table=None):
    """(owner, tab) for the session `pid`: the process that owns the window showing it, and the child of
    that process the tab runs (the shell a GNOME Terminal or kitty tab started). None when no client
    shows it.

    A window holds tabs, not sessions: every pane of one tmux session is shown by one client, in one tab,
    so they all sit in one window. The board used to learn a window per session, and the panes of one
    tmux session ended up sent to three different windows."""
    host = shown_by(pid)
    if not host:
        return None
    table = procs() if table is None else table
    owner = window_pid(host, table)
    chain = ancestors(host)
    at = chain.index(owner) if owner in chain else 0
    tab = chain[at - 1] if at > 0 else host
    # VS Code runs its terminals in a helper process (`code`, under the main `code`) that owns no window:
    # the windows are the main process's. A helper bears its parent's name.
    while (parent := table.get(owner, (0,))[0]) in table and table[parent][3] == table[owner][3]:
        owner = parent
    return owner, tab


def tab_key(tab):
    """The window memory's key for a terminal tab: its pid and its start, so that a pid handed to another
    process later does not inherit the window."""
    return ("tab", tab, round(proc_start_epoch(tab) or 0, 3))


def window_guess(owner, tab, table=None):
    """Which window of `owner` most likely holds `tab`, before the user named one. -1: no idea.

    One process can own several windows (every GNOME Terminal window belongs to `gnome-terminal-server`)
    and nothing outside it says which one holds a given tab. But the helper lists a process's windows in
    creation order, and a window is created with its first tab: when each window holds one tab, the
    n-th tab the terminal opened is in its n-th window. A guess past the last window leaves the choice to
    the helper. The menu (right-click) names the right one when the guess is wrong."""
    table = procs() if table is None else table
    tabs = sorted((p for p, v in table.items() if v[0] == owner), key=lambda p: (table[p][2], p))
    return tabs.index(tab) if tab in tabs else -1


def close_session(r):
    """SIGTERM the CLI of row `r`: Claude runs its SessionEnd hooks, Hermes its memory shutdown (its gateway
    closes the session itself a little later). Desktop app rows are never closed. Returns a status string."""
    if r.kind.endswith("-desktop"):
        return "app: not closed"
    try:
        os.kill(r.pid, signal.SIGTERM)
        return "closed"
    except OSError as e:
        return f"close failed: {e.strerror}"


def learn_window(learned, key, raised, named):
    """What a click teaches the window memory, in `learned`. Returns True when it changed.

    Only a window the user named in the menu is learned. A guess, or the helper's own choice, that came
    up says nothing about where the tab is: the board used to remember those as well, kept its wrong
    guesses for good, and sent a click on a Claude row to the window of a Hermes one. What was learned
    is dropped when the terminal opened or closed a window, which renumbers them."""
    if not key:
        return False
    if named:
        return remember_window(learned, key, raised.index, raised.count)
    old = learned.get(key)
    if old and raised.count and raised.count != old[1]:
        del learned[key]
        return True
    return False


def focus_row(r, window_ordinal=-1, probe=True):
    """Bring the session of row `r` to the front. Returns a `Raise`. `probe=False`: the window is the
    user's word (the menu), not to be asked of the terminal again."""
    if r.url:
        return Raise(open_url(r.url, r.pid if r.kind == "hermes-desktop" else None))
    if r.detached:
        return Raise(f"background session, no terminal (claude attach {r.name})")
    return focus_session(r.focus_pid or r.pid, window_ordinal, probe)


def next_ordinal(known, advance=False, guess=-1):
    """The window a click asks for: the one learned for its session, the next one when the click asked to
    move on, else `guess`. -1 says nothing is known: the desktop helper then chooses.

    A number that comes back is always inside the windows the terminal had when it was learned; the
    counts are checked again by the helper, which drops a stale one instead of raising a stranger."""
    if not known:
        return guess
    return (known[0] + 1) % known[1] if advance else known[0]


def window_to_ask(r, learned, table=None, advance=False, count_of=None):
    """(memory key of its tab, ordinal) for a click on row `r`: the window learned for the tab that shows
    it, else a guess. (None, -1) when no terminal tab shows it: the helper chooses.

    `advance` is the menu's "Next window": the one after what a click would ask for, counted among the
    windows the terminal owns now when nothing was learned (`count_of(owner)`, `list_windows` by default)."""
    if r.url or r.detached:
        return None, -1
    place = tab_of(r.focus_pid or r.pid, table)
    if not place:
        return None, -1
    key = tab_key(place[1])
    known, guess = learned.get(key), window_guess(*place, table)
    if not advance or known:
        return key, next_ordinal(known, advance, guess)
    listed = (count_of or list_windows)(place[0])
    count = listed[0] if listed else 0
    return key, ((max(guess, -1) + 1) % count if count >= 2 else -1)


def window_labels(count, known=None, titles=()):
    """The lines of the window menu: one per window of the terminal, the remembered one ticked, with the
    title that window carries — when it has one of its own (GNOME Terminal titles all of them alike)."""
    return [(("✓ " if known == i else "    ") + f"window {i + 1}/{count}",
             titles[i] if i < len(titles) else "") for i in range(count)]


REPEAT_CLICK_S = 0.5  # a second click on the same row inside this window is the same gesture
STATUS_HOLD_S = 6.0  # how long a click's result keeps the title bar before the count takes it back


def forget_gone_clicks(seen, keys):
    """Drop the click records of rows that are not shown any more: the table is read on every click, and
    an entry per session the board has ever displayed would grow for as long as it runs."""
    for gone in [k for k in seen if k not in keys]:
        del seen[gone]


def repeat_click(seen, key, now=None, window=REPEAT_CLICK_S):
    """True when `key` was clicked less than `window` seconds ago, and record this click otherwise.

    A double click on a row used to focus twice. The second jump can land on another window when the
    sessions share one process (every GNOME Terminal window belongs to the same server pid), so the
    second click of a double click is dropped: one gesture, one focus."""
    now = time.monotonic() if now is None else now
    if now - seen.get(key, -window) < window:
        return True
    seen[key] = now
    return False


# ---------------------------------------------------------------- GUI
def run_gui(args):
    use_xwayland()  # Wayland: re-exec on GDK's X11 backend, the only way to stay on top
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk

    if Gdk.Screen.get_default() is None:
        raise SystemExit("overseer: no display found (DISPLAY / WAYLAND_DISPLAY not set or not reachable).\n"
                         "Run it from your desktop session, or use --list for text output.")
    if not display_is_x11(Gdk.Display.get_default().get_name()):
        print("Overseer: Wayland without XWayland: the board cannot stay above other windows "
              "(OVERSEER_BACKEND=wayland keeps this backend on purpose).", file=sys.stderr)

    Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", True)
    css = Gtk.CssProvider()
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    theme_css = Gtk.CssProvider()  # the chosen theme, on top of the base CSS
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), theme_css,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    mini_css = Gtk.CssProvider()  # minimal mode's tighter cards, over any theme
    zoom = [clamp_zoom(load_state().get("zoom", 1.0))]  # Ctrl+wheel / Ctrl +/-/0
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), mini_css,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)
    write_art()
    cur_theme = [args.theme or load_theme()]

    def load_css():
        """Base, theme and minimal CSS, with their font sizes at the current zoom."""
        css.load_from_data(scale_css(CSS, zoom[0]))
        theme_css.load_from_data(scale_css(THEMES[cur_theme[0]], zoom[0]).encode())
        mini_css.load_from_data(scale_css(MINIMAL_CSS, zoom[0]))

    load_css()
    try:  # taskbar / Alt-Tab icon, also for the settings dialog; a missing file only costs the icon
        Gtk.Window.set_default_icon_from_file(ICON)
    except GLib.Error:
        pass
    win = Gtk.Window(title="Overseer")
    timer_mode = [load_state().get("timer", "age")]  # age / countdown / underline; right-click > Timer
    if timer_mode[0] not in TIMER_MODES:
        timer_mode[0] = "age"
    minimal = [bool(load_state().get("minimal"))]  # one line per session; toggled by ▭ / right-click
    win.set_default_size(round((MINI_W if minimal[0] else FULL_W) * zoom[0]), 120)
    win.set_keep_above(True)
    win.connect("destroy", Gtk.main_quit)
    # Own compact title bar instead of the window manager's one.
    header = Gtk.HeaderBar(show_close_button=True)  # one line: [theme] name | account limits | count + clock [x]
    header.set_decoration_layout(":close")
    win.set_titlebar(header)
    header.set_title("Overseer")  # window title (the bar itself shows its own label)
    listbox = Gtk.ListBox()
    listbox.set_selection_mode(Gtk.SelectionMode.NONE)
    limits_bar = Gtk.Label(label="")
    limits_bar.get_style_context().add_class("subtitle")
    limits_bar.set_ellipsize(3)
    header.set_custom_title(limits_bar)  # empty when the status line does not share the limits
    status = Gtk.Label(label="")  # "4 · 23:31:01", or what the last click did
    status.get_style_context().add_class("subtitle")
    status.set_ellipsize(3)
    status.set_max_width_chars(22)
    header.pack_end(status)
    win.add(listbox)
    expanded = set()  # keys of rows whose ⚠ / ? detail line is open
    pids = {}
    theme = Gtk.IconTheme.get_default()
    # One logo per product; CLI rows get a ">_" badge, desktop-app rows don't.
    icons = {"claude": "claude-desktop", "hermes": "hermes",  # hermes = Nous girl
             "opencode": "ai.opencode.desktop", "codex": "chatgpt", "antigravity": "antigravity"}

    def spark_area(vals):
        """The timeline as thin bars, drawn in the colour of the theme's .chart class."""
        area = css_class(Gtk.DrawingArea(), "chart")
        area.set_size_request(SPARK_BARS * SPARK_PITCH, SPARK_H)
        area.set_valign(Gtk.Align.CENTER)

        def draw(widget, cr):
            c = widget.get_style_context().get_color(Gtk.StateFlags.NORMAL)
            for i, v in enumerate(vals):
                cr.set_source_rgba(c.red, c.green, c.blue, c.alpha if v else c.alpha * 0.35)
                bar = max(1, round(v * SPARK_H))  # nothing added: a 1 px baseline
                cr.rectangle(i * SPARK_PITCH, SPARK_H - bar, SPARK_PITCH - 1, bar)
                cr.fill()
            return False

        area.connect("draw", draw)
        return area

    def css_class(widget, *names):
        for n in names:
            widget.get_style_context().add_class(n)
        return widget

    def logo(kind, px=22):
        """The product icon, px wide; 22 has the '>_' terminal badge, the small minimal one does not."""
        product = kind.split("-")[0]
        badged = px >= 22 and not kind.endswith("-desktop")
        px = round(px * zoom[0])
        if theme.lookup_icon(icons[product], px, 0):  # has_icon() misses /usr/share/pixmaps
            icon = Gtk.Image.new_from_icon_name(icons[product], Gtk.IconSize.DND)
            icon.set_pixel_size(px)
        else:
            # .name carries the theme's text colour: a bare label was invisible on the light themes
            icon = css_class(Gtk.Label(label=product[0].upper()), "name")
        box = Gtk.Overlay()
        box.add(icon)
        box.set_size_request(px + 6, px + 4)
        if badged:
            badge = css_class(Gtk.Label(label=">_"), "badge")
            badge.set_halign(Gtk.Align.END)
            badge.set_valign(Gtk.Align.END)
            box.add_overlay(badge)
        return box

    seen = {}  # session key -> (busy, waiting) at the previous refresh

    def notify(rows):
        """Desktop notification when a session stops working or starts waiting for the user."""
        for r in rows:
            key = (r.kind, r.pid, r.started)  # desktop apps: one pid, many sessions
            was = seen.get(key)
            if was and ((was[0] and not r.busy) or (r.waiting and not was[1])) and not missing("notify-send"):
                msg = f"waits for: {r.waiting}" if r.waiting else "finished"
                subprocess.Popen(["notify-send", "-a", "Overseer", "-i", icons[r.kind.split("-")[0]],
                                  r.name, msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        seen.clear()
        seen.update({(r.kind, r.pid, r.started): (r.busy, r.waiting) for r in rows})

    def collect():
        """Everything slow (/proc, sqlite, git, files), in the worker thread. Returns what the window shows:
        the rows, with their texts and timeline already computed, so drawing touches no shared state."""
        cfg = config()  # re-read here when the file changed: live reload
        rows, total = visible_rows(cfg, show_idle[0])
        record_history(rows)
        f = cfg["fields"]
        for r in rows:
            r.where, r.share = fmt_where(r, f), busy_share(r)
            r.parts = [p for p in (fmt_mem(r.pid) if f["memory"] else "",
                                   f"{r.turns} turns" if r.turns and f["turns"] else "",
                                   fmt_ctx(r, f["percent"]) if f["context"] else "")]
            r.spark = spark_values(r, SPARK_BARS) if r.ctx else []
        if args.notify:
            notify(rows)
        return {"rows": rows, "total": total, "limits": fmt_limits() if args.limits else "", "cfg": cfg}

    show_idle = [False]  # "Show hidden sessions" also turns idle-hiding off, until "Hide idle sessions again"
    frame = {"rows": [], "total": 0, "limits": "", "cfg": DEFAULT_CONFIG}  # the last collection; read and replaced on the GTK thread only
    collecting_now = threading.Lock()  # held while a collection runs: a tick that finds it taken is skipped

    def worker():
        try:
            try:
                result = collect()
            except Exception:  # noqa: BLE001  # a failed collection must not stop the refresh loop
                traceback.print_exc()
                return
            GLib.idle_add(apply, result)
        finally:
            collecting_now.release()

    def apply(result):
        frame.update(result)
        refresh()
        return False

    def tick():
        if collecting_now.acquire(blocking=False):
            threading.Thread(target=worker, daemon=True).start()
        return True

    def mini_line(card, age, r, m):
        """Minimal mode: timer, logo, name at the start; model pill then sign at the end. Without the name,
        the last start item takes the free width so the line still fills the window."""
        card.get_style_context().add_class("minimal")
        start = []
        if m["timer"]:
            start.append(age)
        if m["logo"]:
            start.append(logo(r.kind, 16))
        if m["name"]:
            name = css_class(Gtk.Label(label=r.name, xalign=0), "name")
            name.set_ellipsize(3)
            start.append(name)
        for i, w in enumerate(start):
            grow = i == len(start) - 1
            if grow and not m["name"]:
                w.set_halign(Gtk.Align.START)  # takes the width, stays its own size on the left
            card.pack_start(w, grow, grow, 0)
        if m["sign"] and (recent_error(r) or r.waiting):  # no detail line here: the tooltip says it
            sign = css_class(Gtk.Label(label="⚠" if recent_error(r) else "?"), "plus",
                             "err" if recent_error(r) else "ask")
            card.pack_end(sign, False, False, 0)
        if m["model"] and r.model:
            pill = css_class(Gtk.Label(label=fmt_model(r, {"provider": m["provider"]})), "model")
            pill.set_valign(Gtk.Align.CENTER)
            card.pack_end(pill, False, False, 0)

    def set_minimal(on):
        minimal[0] = on
        save_state("minimal", on)
        refresh()
        win.resize(round((MINI_W if on else FULL_W) * zoom[0]), 1)  # 1: as short as the rows allow

    def fit_height():
        """Shrink the window to its rows, keeping the width the user dragged it to."""
        win.resize(win.get_size()[0], 1)  # 1: as short as the rows allow

    def set_zoom(f):
        f = clamp_zoom(f)
        if f == zoom[0]:
            return
        zoom[0] = f
        save_state("zoom", f)
        load_css()
        refresh()  # logos are drawn at a zoomed px size
        base = MINI_W if minimal[0] else FULL_W
        # the width follows the zoom: base width x zoom, so zooming out shrinks it back too
        w = round(base * f)
        # after the relayout, or the old (wider) content still holds the width when zooming out
        GLib.idle_add(lambda: win.resize(w, 1) and False)
        status.set_text(f"zoom {round(f * 100)}%")

    def on_zoom_key(_w, ev):
        if not ev.state & Gdk.ModifierType.CONTROL_MASK:
            return False
        k = ev.keyval
        if k in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            set_zoom(zoom[0] + 0.1)
        elif k in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            set_zoom(zoom[0] - 0.1)
        elif k in (Gdk.KEY_0, Gdk.KEY_KP_0):
            set_zoom(1.0)
        else:
            return False
        return True

    def on_zoom_scroll(_w, ev):
        if not ev.state & Gdk.ModifierType.CONTROL_MASK:
            return False
        d = ev.direction
        if d == Gdk.ScrollDirection.SMOOTH:
            dy = ev.get_scroll_deltas()[2]
            d = Gdk.ScrollDirection.UP if dy < 0 else Gdk.ScrollDirection.DOWN if dy > 0 else None
        if d == Gdk.ScrollDirection.UP:
            set_zoom(zoom[0] + 0.1)
        elif d == Gdk.ScrollDirection.DOWN:
            set_zoom(zoom[0] - 0.1)
        return True

    win.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
    win.connect("key-press-event", on_zoom_key)
    win.connect("scroll-event", on_zoom_scroll)

    shown_rows = [None]  # row count at the last refresh: a change fits the height

    def refresh():
        """Draw the last collection (GTK thread)."""
        for child in listbox.get_children():
            listbox.remove(child)
        pids.clear()
        rows, total = frame["rows"], frame["total"]
        # yacht's title bar is dark teak above white rows: its limits need the colours for dark surfaces
        limits_bar.set_markup(heat_percents(frame["limits"], "dark" if cur_theme[0] == "yacht" else cur_theme[0]))
        cfg = frame["cfg"]
        f = cfg["fields"]
        cw, cl = thresholds(cfg)  # live: a flag wins, else the config as it is now
        warn_s, limit_s = args.cli_warn or cw, args.cli_limit or cl
        left = f["align"] == "left"
        # busy, up, memory, turns, context: each column as wide as its widest text on the board, measured in
        # pixels (one SizeGroup per column), so the cells line up and sit against the chart. A width in
        # characters cut "412 MB" to "412 …" in proportional fonts: digits are wider than GTK's average char.
        groups = {}

        def column(box, widget, chars, end_side, group=None):
            """A fixed-width cell: the same field lines up on every row, whatever is turned off."""
            if group is not None:
                groups.setdefault(group, Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)).add_widget(widget)
            elif chars:
                widget.set_width_chars(chars)
                widget.set_max_width_chars(chars)
                widget.set_ellipsize(3)
            widget.set_xalign(1 if end_side else 0)
            (box.pack_end if end_side else box.pack_start)(widget, False, False, 0)

        for r in rows:
            card = css_class(Gtk.Box(spacing=10), "card", level(r, warn_s, limit_s))
            now = time.time()
            text, colour, fill, italic = timer_view(r, timer_mode[0], now, cfg)
            age = css_class(Gtk.Label(), "age")
            age.set_markup(f"<i>{escape(text)}</i>" if italic else escape(text))
            if italic:
                age.set_tooltip_text("cache lifetime unknown")
            age.set_width_chars(6)
            age.set_valign(Gtk.Align.CENTER)
            if colour:
                line = (line_colour(r, now, cfg), fill) if fill else None
                prov = Gtk.CssProvider()
                prov.load_from_data(age_css(cur_theme[0], colour, line).encode())
                for w in (card, age):
                    w.get_style_context().add_provider(prov, Gtk.STYLE_PROVIDER_PRIORITY_USER)
            if minimal[0]:  # one line: only the [minimal] items, no bottom box, [fields] ignored
                mini_line(card, age, r, cfg["minimal"])
            else:
                top = Gtk.Box(spacing=6)
                name = css_class(Gtk.Label(label=r.name, xalign=0), "name")
                name.set_ellipsize(3)
                if left:
                    name.set_width_chars(28)
                    name.set_max_width_chars(28)
                top.pack_start(name, not left, not left, 0)
                th = cur_theme[0]
                up_sec = time.time() - r.started if r.started else 0
                cells = []  # (widget, column, markup) from the name outwards: busy, up, model
                if f["busy"]:
                    cells.append((Gtk.Label(), "busy", heat_percents(r.share, th) if r.share else ""))
                if f["uptime"]:
                    cells.append((Gtk.Label(), "up", heat("up " + fmt_age(up_sec), up_sec / RED_UP, th) if r.started else ""))
                if f["model"]:  # the pill: short provider then model, "anth opus-5-5"; a long model is cut at 18
                    cells.append((Gtk.Label(), "model", escape(fmt_model(r, f))))
                for w, col, markup in (cells if left else reversed(cells)):
                    css_class(w, "model" if col == "model" else "cwd").set_markup(markup)
                    if col == "model":
                        column(top, w, 18, not left)
                    else:
                        column(top, w, 0, not left, col)
                if recent_error(r) or r.waiting:  # sign: ⚠ error, ? waits for you; click to show / hide
                    warn = css_class(Gtk.Button(label="⚠" if recent_error(r) else "?"), "plus",
                                     "err" if recent_error(r) else "ask")
                    warn.set_relief(Gtk.ReliefStyle.NONE)
                    wkey = tuple(row_key(r))
                    warn.connect("clicked", lambda _b, k=wkey: toggle(k))
                    (top.pack_start if left else top.pack_end)(warn, False, False, 0)
                bottom = Gtk.Box(spacing=6)
                where = css_class(Gtk.Label(label=r.where, xalign=0), "cwd")
                where.set_ellipsize(1)
                if left:
                    where.set_width_chars(28)
                    where.set_max_width_chars(28)
                bottom.pack_start(where, not left, not left, 0)
                if f["chart"]:
                    bottom.pack_end(spark_area(r.spark), False, False, 0)  # rightmost: all charts line up
                shades = {fmt_ctx(r, f["percent"]): (r.ctx or 0) / RED_CTX, f"{r.turns} turns": (r.turns or 0) / RED_TURNS}
                cells = [(p, i) for i, (p, on) in enumerate(zip(r.parts, (f["memory"], f["turns"], f["context"]))) if on]
                for p, col in (cells if left else reversed(cells)):
                    label = css_class(Gtk.Label(), "cwd")
                    label.set_markup(heat(p, shades[p], th) if p in shades and p else escape(p))
                    column(bottom, label, 0, not left, col)
                text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
                text.pack_start(top, False, False, 0)
                text.pack_start(bottom, False, False, 0)
                key = tuple(row_key(r))
                if (recent_error(r) or r.waiting) and key in expanded:
                    detail = css_class(Gtk.Label(label=fmt_detail(r), xalign=0), "cwd")
                    detail.set_ellipsize(3)
                    text.pack_start(detail, False, False, 0)
                card.pack_start(age, False, False, 0)
                card.pack_start(logo(r.kind), False, False, 0)
                card.pack_start(text, True, True, 0)
            row = Gtk.ListBoxRow()
            ebox = Gtk.EventBox()  # gets the right-click before the list box's own click gesture
            ebox.add(card)
            ebox.connect("button-press-event", on_button, r)
            row.add(ebox)
            tip = f"{r.kind} · pid {r.pid}" + (f" · waits for: {r.waiting}" if r.waiting else "")
            if minimal[0]:  # the line hides most of it: the tooltip keeps the full info
                tip += "".join(f"\n{p}" for p in (r.name, r.where, fmt_model(r), fmt_meta(r)) if p)
            row.set_tooltip_text(tip + " — click to focus")
            listbox.add(row)
            pids[row] = r
        forget_gone_clicks(clicked, {tuple(row_key(r)) for r in rows})
        hidden = f" · {total - len(rows)} hidden" if total > len(rows) else ""
        # A click's result stays readable for a few seconds: the refresh used to wipe it at once.
        if time.monotonic() - status_shown[0] > STATUS_HOLD_S:
            src = source_error_lines()
            errs = list(_CFG["errors"]) + [t for _, t in src]
            head = ("config error" if _CFG["errors"] else "") or ", ".join(s for s, _ in src)
            status.set_text(head or f"{len(rows)}{hidden} · {time.strftime('%H:%M:%S')}")
            status.set_tooltip_text("\n".join(errs) if errs else None)
        listbox.show_all()
        if len(rows) != shown_rows[0]:
            shown_rows[0] = len(rows)
            fit_height()
        return True

    def toggle(key):
        expanded.symmetric_difference_update({key})
        GLib.idle_add(lambda: (refresh(), False)[1])  # not inside the button's own signal: refresh destroys the button

    busy_lock = threading.Lock()
    clicked = {}  # row key -> monotonic time of its last click, so a double click counts once

    status_shown = [0.0]  # monotonic time a click's result was last written: the count waits its turn

    def show_status(text):
        """What the last click did. Short enough for the title bar; the long form is the tooltip."""
        status_shown[0] = time.monotonic()
        status.set_text(text)
        # Statuses that carry window numbers ("ok (win 2/2)") are documented with N in place of the digits.
        status.set_tooltip_text(STATUS_HELP.get(text) or STATUS_HELP.get(re.sub(r"\d", "N", text), text))

    windows = load_windows()  # row key -> (index, count): the window of its terminal holding this session

    def focus(r, ordinal=None, advance=False):
        """Bring row `r` forward. `ordinal` is the window the user named in the menu, `advance` the menu's
        "Next window": both say where the tab is, and are learned. A plain click only asks."""
        if repeat_click(clicked, tuple(row_key(r))):  # a double click is one gesture, not two jumps
            return
        if busy_lock.acquire(blocking=False):  # ignore a second click while one focus runs
            try:
                try:
                    # the window learned for its tab, else a guess
                    key, asked = window_to_ask(r, windows, proc_table(), advance)
                    named = ordinal is not None or advance
                    raised = focus_row(r, asked if ordinal is None else ordinal, probe=not named)
                except Exception as e:  # noqa: BLE001
                    key, raised = None, Raise(f"error: {e}")
                if learn_window(windows, key, raised, named=ordinal is not None or advance):
                    save_windows(windows)  # a restart of the board must not have to learn it again
            finally:
                busy_lock.release()
            GLib.idle_add(show_status, raised.status)

    def window_menu(r):
        """The windows of this row's terminal, to name the one that holds it. None when there are not
        several to choose from, or when the extension cannot list them.

        Nothing outside the terminal says which of its windows holds a session, and the guess can be
        wrong: this list lets the user say once, and the answer is remembered (and written to disk)."""
        place = None if r.url or r.detached else tab_of(r.focus_pid or r.pid)
        listed = list_windows(place[0]) if place else None  # the terminal's windows, not tmux's: it has none
        if not listed or listed[0] < 2:  # one window needs no menu: a click already raises it
            return None
        count, titles = listed
        known = windows.get(tab_key(place[1]))
        sub = Gtk.Menu()
        for i, (label, title) in enumerate(window_labels(count, known[0] if known else None, titles)):
            item = Gtk.MenuItem(label=label)
            if title:
                item.set_tooltip_text(title)  # what that window holds, when the terminal titles it
            item.connect("activate", lambda _i, n=i: threading.Thread(
                target=focus, args=(r, n), daemon=True).start())
            sub.append(item)
        return sub

    def on_click(_lb, row):
        r = pids.get(row)
        if r:
            threading.Thread(target=focus, args=(r,), daemon=True).start()

    def hide(r):
        save_hidden(load_hidden() + [row_key(r)])
        frame["rows"] = [x for x in frame["rows"] if x is not r]
        refresh()

    def show_all_hidden():
        save_hidden([])
        show_idle[0] = True  # the idle-hidden ones too: they are in the "N hidden" count
        tick()  # the hidden rows are not in the last collection: collect again (skipped if one is running)

    def pick_theme(name):
        cur_theme[0] = name
        save_theme(name)
        load_css()
        refresh()  # the heat colours depend on the theme
        fit_height()  # paddings and fonts differ: no empty band left at the bottom

    def glitch():
        """CRT theme: a short colour-split flicker at random moments (CSS class 'glitch' on the window)."""
        if cur_theme[0] == "crt":
            ctx = win.get_style_context()
            ctx.add_class("glitch")
            GLib.timeout_add(random.choice((70, 110, 160)), lambda: (ctx.remove_class("glitch"), False)[1])
            if random.random() < 0.3:  # sometimes a quick second one
                GLib.timeout_add(260, glitch_once)
        GLib.timeout_add(random.randint(3000, 11000), glitch)
        return False

    def glitch_once():
        ctx = win.get_style_context()
        ctx.add_class("glitch")
        GLib.timeout_add(60, lambda: (ctx.remove_class("glitch"), False)[1])
        return False

    def pick_timer(mode):
        timer_mode[0] = mode
        save_state("timer", mode)
        refresh()

    def timer_menu():
        sub = Gtk.Menu()
        for mode in TIMER_MODES:
            item = Gtk.MenuItem(label=("✓ " if mode == timer_mode[0] else "    ") + mode)
            item.connect("activate", lambda _i, m=mode: pick_timer(m))
            sub.append(item)
        return sub

    def theme_menu():
        sub = Gtk.Menu()
        for name in THEMES:
            item = Gtk.MenuItem(label=("✓ " if name == cur_theme[0] else "    ") + name)
            item.connect("activate", lambda _i, n=name: pick_theme(n))
            sub.append(item)
        return sub

    def on_theme_button(btn):
        menu = theme_menu()
        menu.show_all()
        menu.popup_at_widget(btn, Gdk.Gravity.SOUTH_WEST, Gdk.Gravity.NORTH_WEST, None)
        menu_ref[0] = menu

    theme_btn = Gtk.Button(label="◐")
    theme_btn.set_tooltip_text("Theme")
    theme_btn.connect("clicked", on_theme_button)
    header.pack_start(theme_btn)
    mini_btn = Gtk.Button(label="▭")
    mini_btn.set_tooltip_text("Minimal")
    mini_btn.connect("clicked", lambda _b: set_minimal(not minimal[0]))
    header.pack_start(mini_btn)
    title = Gtk.Label(label="Overseer")
    title.get_style_context().add_class("title")
    header.pack_start(title)

    def on_button(_w, event, r=None):
        """Right-click menu: hide this session (until its process ends) / show hidden ones."""
        if event.button != 3:
            return False
        menu = Gtk.Menu()
        if r:
            item = Gtk.MenuItem(label="Hide this session")
            item.connect("activate", lambda _i: hide(r))
            menu.append(item)
            item = Gtk.MenuItem(label="Next window of this terminal")
            item.connect("activate", lambda _i: threading.Thread(target=focus, args=(r, None, True),
                                                                 daemon=True).start())
            menu.append(item)
            if (sub := window_menu(r)):  # which window holds it: say it once, the board keeps it
                pick = Gtk.MenuItem(label="Window of this terminal")
                pick.set_submenu(sub)
                menu.append(pick)
            if not r.kind.endswith("-desktop"):
                item = Gtk.MenuItem(label="Close session…")
                item.connect("activate", lambda _i: confirm_close(r))
                menu.append(item)
        if load_hidden() or frame["total"] > len(frame["rows"]):
            item = Gtk.MenuItem(label="Show hidden sessions")
            item.connect("activate", lambda _i: show_all_hidden())
            menu.append(item)
        if show_idle[0] and frame["cfg"]["hide"]["after"]:
            item = Gtk.MenuItem(label="Hide idle sessions again")
            item.connect("activate", lambda _i: (show_idle.__setitem__(0, False), tick()))
            menu.append(item)
        item = Gtk.CheckMenuItem(label="Minimal")
        item.set_active(minimal[0])
        item.connect("toggled", lambda i: set_minimal(i.get_active()))
        menu.append(item)
        parent = Gtk.MenuItem(label="Theme")
        parent.set_submenu(theme_menu())
        menu.append(parent)
        parent = Gtk.MenuItem(label="Timer")
        parent.set_submenu(timer_menu())
        menu.append(parent)
        item = Gtk.MenuItem(label="Edit config…")
        item.connect("activate", lambda _i: subprocess.Popen(["xdg-open", ensure_config()]))
        menu.append(item)
        if menu.get_children():
            menu.show_all()
            menu.popup_at_pointer(event)
        menu_ref[0] = menu  # keep a reference while it is open
        return True

    def confirm_close(r):
        dialog = Gtk.MessageDialog(transient_for=win, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.OK_CANCEL, text=f"Close {r.name}?")
        dialog.format_secondary_text(f"{r.kind} · pid {r.pid} gets SIGTERM, as when its terminal closes.")
        ok = dialog.run() == Gtk.ResponseType.OK
        dialog.destroy()
        if ok:
            show_status(close_session(r))

    menu_ref = [None]
    listbox.connect("row-activated", on_click)
    listbox.connect("button-press-event", on_button)  # empty area: "show hidden" only
    tick()
    GLib.timeout_add_seconds(args.interval, tick)
    GLib.timeout_add(5000, glitch)
    win.show_all()
    Gtk.main()


def row_key(r):
    """Identity of a session across refreshes (desktop apps: one pid, many sessions)."""
    return [r.kind, r.pid, round(r.started or 0, 3)]


def load_hidden():
    keys = load_state().get("hidden")
    if not isinstance(keys, list):
        return []
    return [k for k in keys if proc_stat(k[1])]  # process gone: its sessions show again


def save_hidden(keys):
    save_state("hidden", keys)


def load_windows():
    """The window of its terminal learned for each tab last time, as {tab key: (index, count)}.

    One GNOME Terminal process owns every one of its windows, so a pid alone does not say which one
    holds a tab: the window the user named is remembered here, across restarts of the board. An
    entry whose tab closed is dropped, and so is anything unreadable — a bad file must not stop
    the board from starting. So are the entries of the boards that learned a window per session, and
    learned every guess with it: they are what sent clicks to the wrong window."""
    rows = load_state().get("windows")
    learned = {}
    for entry in rows if isinstance(rows, list) else []:
        try:
            key, index, count = entry
            key = tuple(key)
            if key[0] == "tab" and count >= 2 and tab_key(key[1]) == key:  # the same tab, still open
                learned[key] = (int(index), int(count))
        except (TypeError, ValueError, IndexError):
            continue
    return learned


def save_windows(learned):
    """Write what this board has learned; a load drops the entries whose process has ended.

    The "windows" key is a cache: two boards can run at once (one started at login, one by hand),
    each writes what it knows and the last one wins. It is deliberately not merged with the key on disk
    — merging would bring back the entries a board has just dropped because its terminal changed shape,
    and a stale window number raises a stranger. save_state writes through a temporary file and a rename,
    so a board reading at that moment sees one file or the other, never half of one."""
    save_state("windows", [[list(k), i, c] for k, (i, c) in learned.items()])


def remember_window(learned, key, index, count):
    """Record which window of its terminal holds `key`, in `learned`. Returns True when it changed.

    Window numbers only mean something for one shape of the terminal: a window opened or closed
    renumbers them, so a count that no longer matches drops what was learned instead of raising a
    stranger on the next click — the click guesses again and the menu lets the user name the window."""
    old = learned.get(key)
    if count < 2:  # one window: nothing to remember
        if old is None:
            return False
        learned.pop(key, None)
        return True
    if old and old[1] != count:
        learned.pop(key, None)
        return True
    if old == (index, count):
        return False
    learned[key] = (index, count)
    return True


def visible_rows(cfg=None, show_idle=False):
    """Rows not hidden by hand nor dead for longer than [hide] after (unless show_idle); and the total count."""
    hidden = load_hidden()
    rows = all_rows()
    after = 0 if show_idle else (cfg or config())["hide"]["after"]
    keep = hide_dead([r for r in rows if row_key(r) not in hidden], after)
    return keep, len(rows)


def next_row(rows, limit, now=None):
    """The session to handle next: one waiting for you (oldest first), else the idle one closest
    to losing its cache, else the most recent idle one. None if all are busy.
    A row without cache data counts as warm for `limit` s after its last activity."""
    now = time.time() if now is None else now
    idle = [r for r in rows if not r.busy]
    waiting = [r for r in idle if r.waiting]
    if waiting:
        return max(waiting, key=lambda r: max(0, now - r.since))
    left = {}
    for r in idle:
        t = r.cache_until - now if r.cache_until is not None else limit - max(0, now - r.since)
        if t > 0:
            left[id(r)] = t
    warm = [r for r in idle if id(r) in left]
    if warm:
        return min(warm, key=lambda r: left[id(r)])
    return min(idle, key=lambda r: max(0, now - r.since), default=None)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--version", action="version", version=f"overseer {__version__}")
    ap.add_argument("--warn", type=int, default=0, help="yellow after N s idle (default: config, 300)")
    ap.add_argument("--limit", type=int, default=0, help="red after N s idle (default: config, 3600)")
    ap.add_argument("--interval", type=int, default=10, help="refresh period in s (default 10)")
    ap.add_argument("--no-notify", dest="notify", action="store_false",
                    help="no desktop notification when a session finishes or waits for you")
    ap.add_argument("--theme", choices=list(THEMES), help="colour theme (default: the last one picked in the right-click menu)")
    ap.add_argument("--no-limits", dest="limits", action="store_false", help="hide the account limits bar")
    ap.add_argument("--list", action="store_true", help="print once and exit")
    ap.add_argument("--focus", type=int, metavar="PID", help="focus terminal tab / app window of PID and exit")
    ap.add_argument("--next", action="store_true",
                    help="focus the session to handle next (waiting for you, else cache closest to expiry)")
    ap.add_argument("--uninstall", action="store_true", help="remove every file Overseer put on this machine")
    ap.add_argument("--yes", action="store_true", help="with --uninstall: do not ask")
    args = ap.parse_args()
    if args.uninstall:
        sys.exit(uninstall(args.yes))
    ensure_config()  # the file is there to be found and edited
    if not os.environ.get("OVERSEER_CONFIG"):
        migrate_state(OLD_CACHE, STATE)  # one time: the old ~/.cache/overseer files into state.json
    args.cli_warn, args.cli_limit = args.warn, args.limit
    cw, cl = thresholds()
    args.warn, args.limit = args.warn or cw, args.limit or cl
    if args.focus:
        print(focus_session(args.focus))  # Raise prints its status
    elif args.next:
        r = next_row(visible_rows()[0], args.warn)  # the prompt cache lasts ~5 min: the 1st colour step
        print(f"{r.name} ({'busy' if r.busy else fmt_age(r.age)}): {focus_row(r)}" if r
              else "no idle session")
    elif args.list:
        for r in all_rows():
            print(f"{level(r, args.warn, args.limit):5} {'busy' if r.busy else fmt_age(r.age):>7} "
                  f"{r.kind:14} pid={r.pid:<8} {fmt_model(r):29} {fmt_up(r):10} {fmt_meta(r):30} {r.name}  "
                  f"{r.cwd.replace(HOME, '~')}{fmt_cache(r)}")
    else:
        run_gui(args)


if __name__ == "__main__":
    main()
