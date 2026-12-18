"""Unit tests for overseer.py: pure helpers, with fixtures built in temp folders (no /proc, no real home)."""
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import overseer


def row(**kw):
    args = {"kind": "claude", "name": "x", "cwd": "/x", "pid": 1, "busy": False, "since": time.time()}
    args.update(kw)
    return overseer.Row(**args)


class Formatting(unittest.TestCase):
    def test_fmt_age(self):
        self.assertEqual(overseer.fmt_age(0), "<1m")
        self.assertEqual(overseer.fmt_age(65), "1m")
        self.assertEqual(overseer.fmt_age(3599), "59m")
        self.assertEqual(overseer.fmt_age(3600), "1h00m")
        self.assertEqual(overseer.fmt_age(7500), "2h05m")

    def test_fmt_tok(self):
        self.assertEqual(overseer.fmt_tok(999), "999")
        self.assertEqual(overseer.fmt_tok(1500), "2k")
        self.assertEqual(overseer.fmt_tok(156_000), "156k")
        self.assertEqual(overseer.fmt_tok(1_250_000), "1.2M")


class Levels(unittest.TestCase):
    def test_level(self):
        now = time.time()
        self.assertEqual(overseer.level(row(busy=True), 240, 300), "busy")
        self.assertEqual(overseer.level(row(waiting="ok?"), 240, 300), "wait")
        self.assertEqual(overseer.level(row(since=now - 10), 240, 300), "ok")
        self.assertEqual(overseer.level(row(since=now - 250), 240, 300), "warn")
        self.assertEqual(overseer.level(row(since=now - 400), 240, 300), "late")

    def test_next_row(self):
        now = time.time()
        busy = row(name="busy", busy=True)
        fresh = row(name="fresh", since=now - 10)
        old = row(name="old", since=now - 200)
        gone = row(name="gone", since=now - 900)
        waiting = row(name="waiting", since=now - 50, waiting="y/n")
        self.assertIsNone(overseer.next_row([busy], 300))
        self.assertIs(overseer.next_row([busy, fresh, old], 300), old)  # closest to losing its cache
        self.assertIs(overseer.next_row([fresh, old, waiting], 300), waiting)
        self.assertIs(overseer.next_row([gone, row(name="g2", since=now - 1200)], 300), gone)  # all late: most recent

    def test_next_row_cache_branches(self):
        now = 1_000_000.0

        def cached(mins):
            r = row(name=f"c{mins}", since=now - mins * 60)
            r.cache_until = now - mins * 60 + 3600
            return r
        waiting = row(name="w", since=now - 5, waiting="y/n")
        a, b, c = cached(10), cached(20), cached(40)
        self.assertIs(overseer.next_row([a, b, c, waiting], 300, now), waiting)
        self.assertIs(overseer.next_row([a, b, c], 300, now), c)  # least cache time left
        n1, n2 = row(name="n1", since=now - 60), row(name="n2", since=now - 200)
        self.assertIs(overseer.next_row([n1, n2], 300, now), n2)  # no cache data: the warn rule
        cold = [row(name="k1", since=now - 900), row(name="k2", since=now - 2000)]
        cold[0].cache_until = now - 10
        self.assertIs(overseer.next_row(cold, 300, now), cold[0])  # all cold: most recent


class SourceIsolation(unittest.TestCase):
    def setUp(self):
        overseer._SOURCE_REPORTED.clear()

    def patched(self):
        ok = row(name="fine")
        names = ["claude_rows", "hermes_rows", "hermes_desktop_rows", "opencode_rows", "codex_rows",
                 "codex_desktop_rows", "agy_rows", "agy_desktop_rows"]
        stack = [mock.patch.object(overseer, n, return_value=[]) for n in names]
        stack[0] = mock.patch.object(overseer, "claude_rows", return_value=[ok])
        stack[4] = mock.patch.object(overseer, "codex_rows", side_effect=KeyError("startedAt"))
        return stack

    def test_all_rows_reports_failing_source(self):
        from contextlib import ExitStack
        with ExitStack() as st:
            for p in self.patched():
                st.enter_context(p)
            st.enter_context(mock.patch.object(overseer, "apply_cache_rules"))
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rows = overseer.all_rows()
                overseer.all_rows()
        self.assertEqual([r.name for r in rows], ["fine"])
        self.assertIn("codex", overseer.SOURCE_ERRORS)
        self.assertEqual(err.getvalue().count("codex: read error"), 1)  # once, not per refresh

    def test_list_prints_rows_and_error(self):
        from contextlib import ExitStack
        with ExitStack() as st:
            for p in self.patched():
                st.enter_context(p)
            st.enter_context(mock.patch.object(overseer, "apply_cache_rules"))
            st.enter_context(mock.patch.object(overseer, "ensure_config"))
            st.enter_context(mock.patch.dict(os.environ, {"OVERSEER_CONFIG": "/nonexistent"}))
            st.enter_context(mock.patch.object(sys, "argv", ["overseer", "--list"]))
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                overseer.main()
        self.assertIn("fine", out.getvalue())
        self.assertIn("codex: read error: KeyError 'startedAt'", err.getvalue())


class Limits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old = overseer.LIMITS
        self.addCleanup(setattr, overseer, "LIMITS", self.old)
        overseer.LIMITS = os.path.join(self.tmp.name, "limits.json")
        self.now = 1_000_000_000.0

    def write(self, updated, five, week):
        with open(overseer.LIMITS, "w") as f:
            json.dump({"updated": updated, "rate_limits": {
                "five_hour": {"used_percentage": 42.4, "resets_at": five},
                "seven_day": {"used_percentage": 61.0, "resets_at": week}}}, f)

    def test_fresh(self):
        self.write(self.now - 30, self.now + 3600, self.now + 7 * 86400 / 2)
        self.assertEqual(overseer.fmt_limits(self.now), "5h 42% · week 61% · 50% of the week gone")

    def test_stale(self):
        self.write(self.now - 1380, self.now + 3600, self.now + 7 * 86400 / 2)
        self.assertTrue(overseer.fmt_limits(self.now).endswith("(as of 23m ago)"))

    def test_window_over(self):
        self.write(self.now - 30, self.now - 1, self.now + 7 * 86400 / 2)
        self.assertTrue(overseer.fmt_limits(self.now).startswith("5h 0% · week 61%"))

    def test_missing_file(self):
        self.assertEqual(overseer.fmt_limits(self.now), "")


class Transcripts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    @staticmethod
    def event(ts, kind, payload):
        return json.dumps({"timestamp": ts.isoformat().replace("+00:00", "Z"), "type": kind, "payload": payload})

    def rollout(self, *events):
        path = os.path.join(self.tmp.name, "rollout.jsonl")
        with open(path, "w") as f:
            f.write("\n".join(events) + "\n")
        return path

    def test_codex_busy_and_idle(self):
        t = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        ctx = self.event(t, "turn_context", {"model": "gpt-x"})
        usage = self.event(t, "event_msg", {"type": "token_count", "info": {
            "last_token_usage": {"total_tokens": 1234}, "model_context_window": 9999}})
        start = self.event(t, "event_msg", {"type": "task_started", "turn_id": "t1"})
        done = self.event(t, "event_msg", {"type": "task_complete", "turn_id": "t1"})
        busy = overseer.codex_rollout(self.rollout(ctx, start, usage))
        self.assertEqual(busy, (t.timestamp(), True, "gpt-x", 1234, 9999))
        idle = overseer.codex_rollout(self.rollout(ctx, start, usage, done))
        self.assertFalse(idle[1])

    def test_codex_external_import_and_missing(self):
        t = datetime(2026, 1, 1, tzinfo=timezone.utc)
        path = self.rollout(self.event(t, "event_msg", {"type": "task_complete", "turn_id": "external-import-1"}))
        self.assertIsNone(overseer.codex_rollout(path))
        self.assertIsNone(overseer.codex_rollout(os.path.join(self.tmp.name, "nope.jsonl")))

    def test_claude_error(self):
        def line(ts, text, err=True):
            d = {"timestamp": ts, "message": {"content": [{"type": "text", "text": text}]}}
            if err:
                d["isApiErrorMessage"] = True
            return json.dumps(d, separators=(",", ":"))
        tail = "\n".join([line("2026-01-01T00:00:00Z", "old\nmore"), line("2026-01-01T00:01:00Z", "overloaded\nretry"),
                          line("2026-01-01T00:02:00Z", "fine", err=False), "garbage"])
        ts, text = overseer.claude_error(tail)
        self.assertEqual(text, "overloaded")
        self.assertEqual(ts, datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc).timestamp())
        self.assertIsNone(overseer.claude_error(line("2026-01-01T00:00:00Z", "fine", err=False)))


class HermesAssign(unittest.TestCase):
    def test_two_processes_one_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "state.db")
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE sessions (id TEXT, started_at REAL, cwd TEXT, source TEXT, created_source TEXT)")
            con.execute("CREATE TABLE messages (session_id TEXT, timestamp REAL)")
            for sid, started, last in (("s-old", 1000, 1500), ("s-new", 2000, 2500)):
                con.execute("INSERT INTO sessions VALUES (?, ?, '/proj', 'cli', NULL)", (sid, started))
                con.execute("INSERT INTO messages VALUES (?, ?)", (sid, last))
            con.commit()
            con.close()
            procs = [(11, 990, "/proj"), (22, 1990, "/proj")]  # (pid, start epoch, cwd)
            # the newest process claims the most recently active session, the older one gets the other
            self.assertEqual(overseer.hermes_assign(db, procs), {22: "s-new", 11: "s-old"})
            self.assertEqual(overseer.hermes_assign(os.path.join(tmp, "missing.db"), procs), {})


    def test_new_inside_a_running_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "state.db")
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE sessions (id TEXT, started_at REAL, cwd TEXT, source TEXT, created_source TEXT)")
            con.execute("CREATE TABLE messages (session_id TEXT, timestamp REAL)")
            # /new: the old session goes quiet, then a session without a folder begins in the same process
            for sid, started, last, cwd in (("s-old", 1000, 1500, "/proj"), ("s-new", 1600, 1700, None)):
                con.execute("INSERT INTO sessions VALUES (?, ?, ?, 'cli', NULL)", (sid, started, cwd))
                con.execute("INSERT INTO messages VALUES (?, ?)", (sid, last))
            con.commit()
            con.close()
            self.assertEqual(overseer.hermes_assign(db, [(11, 990, "/proj")]), {11: "s-new"})

    def test_session_born_just_before_a_fresh_process(self):
        """Hermes can date a session ~1.5 min before its process: it goes to that fresh process, not to an
        older CLI whose own session went quiet earlier (that one just did /new)."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "state.db")
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE sessions (id TEXT, started_at REAL, cwd TEXT, source TEXT, created_source TEXT)")
            con.execute("CREATE TABLE messages (session_id TEXT, timestamp REAL)")
            for sid, started, last, cwd in (("s-old", 1000, 1500, "/proj"), ("s-new", 1600, 1700, None),
                                            ("s-fresh", 5000, 5300, None)):
                con.execute("INSERT INTO sessions VALUES (?, ?, ?, 'cli', NULL)", (sid, started, cwd))
                con.execute("INSERT INTO messages VALUES (?, ?)", (sid, last))
            con.commit()
            con.close()
            self.assertEqual(overseer.hermes_assign(db, [(11, 990, "/proj"), (22, 5098, "/proj")]),
                             {11: "s-new", 22: "s-fresh"})

    def test_tty_session_file(self):
        """Hermes writes the current session of each terminal to terminal-sessions/tty-dev-pts-N."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "state.db")
            os.mkdir(os.path.join(tmp, "terminal-sessions"))
            tty = os.readlink("/proc/self/fd/0") if os.path.exists("/proc/self/fd/0") else ""
            if not tty.startswith("/dev/"):
                self.skipTest("stdin is not a terminal")
            path = os.path.join(tmp, "terminal-sessions", "tty-" + tty.strip("/").replace("/", "-"))
            with open(path, "w") as f:
                json.dump({"session_id": "s-tty", "ts": 1000}, f)
            self.assertEqual(overseer.hermes_tty_session(db, os.getpid(), 990), "s-tty")
            self.assertIsNone(overseer.hermes_tty_session(db, os.getpid(), 2000))  # older than the process

    def test_local_source(self):
        """Hermes now writes source 'local' and puts the origin in created_source: a 'cli' one is a CLI session,
        a 'desktop' one belongs to the desktop app."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "state.db")
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE sessions (id TEXT, started_at REAL, cwd TEXT, source TEXT, created_source TEXT)")
            con.execute("CREATE TABLE messages (session_id TEXT, timestamp REAL)")
            for sid, created in (("s-cli", "cli"), ("s-app", "desktop")):
                con.execute("INSERT INTO sessions VALUES (?, 1000, '/proj', 'local', ?)", (sid, created))
                con.execute("INSERT INTO messages VALUES (?, 1500)", (sid,))
            con.commit()
            con.close()
            self.assertEqual(overseer.hermes_assign(db, [(11, 990, "/proj")]), {11: "s-cli"})


class OpenUrl(unittest.TestCase):
    def test_app_relaunch(self):
        """An app with no link handler gets the link through a second launch of its own binary and flags."""
        # sleep would reject --flag and exit before the test reads its /proc; python keeps the flag as argv
        app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "--flag"])
        try:
            with mock.patch.object(overseer.subprocess, "run") as run:
                self.assertEqual(overseer.open_url("hermes://open/s1", app.pid), "ok (opened in app)")
            self.assertEqual(run.call_args[0][0],
                             [os.readlink(f"/proc/{app.pid}/exe"), "-c", "import time; time.sleep(60)", "--flag",
                              "hermes://open/s1"])
        finally:
            app.kill()
            app.wait()
        self.assertEqual(overseer.open_url("hermes://open/s1", app.pid), "app gone")


class CloseSession(unittest.TestCase):
    def test_sigterm_cli_never_app(self):
        p = subprocess.Popen(["sleep", "60"])
        row = overseer.Row("hermes", "x", "/", p.pid, False, 0)
        self.assertEqual(overseer.close_session(row), "closed")
        self.assertEqual(p.wait(timeout=5), -15)
        app = overseer.Row("claude-desktop", "x", "/", os.getpid(), False, 0)
        self.assertEqual(overseer.close_session(app), "app: not closed")

    def test_a_cli_with_no_chat_takes_nobody_s_session(self):
        """Three CLIs in one folder: two started seconds apart, chatting, and one just opened. The rows of
        a session appear with the first message, long after the id the CLI gave it at its start."""
        def sid(epoch, tail):
            return time.strftime("%Y%m%d_%H%M%S", time.localtime(epoch)) + "_" + tail
        t = 1_800_000_000
        ses1, ses2 = sid(t + 2, "3b00c0"), sid(t + 11, "2c5b11")
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "state.db")
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE sessions (id TEXT, started_at REAL, cwd TEXT, source TEXT)")
            con.execute("CREATE TABLE messages (session_id TEXT, timestamp REAL)")
            # (id, first message = started_at, last message): ses2 is still busy when the third CLI opens
            for s, first, last in ((ses1, t + 390, t + 392), (ses2, t + 27, t + 600)):
                con.execute("INSERT INTO sessions VALUES (?, ?, '/w', 'cli')", (s, first))
                con.execute("INSERT INTO messages VALUES (?, ?)", (s, last))
            con.commit()
            con.close()
            procs = [(1, t, "/w"), (2, t + 9, "/w"), (3, t + 410, "/w")]
            self.assertEqual(overseer.hermes_assign(db, procs), {1: ses1, 2: ses2})

    def test_birth_comes_from_the_id(self):
        epoch = time.mktime((2026, 12, 17, 20, 6, 48, 0, 0, -1))
        self.assertEqual(overseer.hermes_birth("20261217_200648_3b00c0", 5.0), epoch)
        self.assertEqual(overseer.hermes_birth("s-old", 5.0), 5.0)
        self.assertEqual(overseer.hermes_birth("20261399_250000_x", 5.0), 5.0)


class ClaudeJobs(unittest.TestCase):
    """claude_rows() on a fake CLAUDE_CONFIG_DIR; the pid files point to real `sleep` processes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir, self.procs, self.old_dir = self.tmp.name, [], overseer.CLAUDE_DIR
        os.makedirs(f"{self.dir}/sessions")
        os.makedirs(f"{self.dir}/projects/p")
        overseer.CLAUDE_DIR = self.dir
        overseer._TRANSCRIPT_START.clear()  # keyed by session id, which the tests reuse
        overseer._COUNTS.clear()

    def tearDown(self):
        overseer.CLAUDE_DIR = self.old_dir
        for p in self.procs:
            p.kill()
            p.wait()
        self.tmp.cleanup()

    def session(self, kind, sid, cwd="/proj", started=1000, transcript=False, **extra):
        p = subprocess.Popen(["sleep", "60"])
        self.procs.append(p)
        d = {"pid": p.pid, "procStart": str(overseer.proc_stat(p.pid)[2]), "sessionId": sid, "cwd": cwd,
             "startedAt": started * 1000, "kind": kind, "status": "idle", "name": f"{kind}-{sid[:4]}"}
        d.update(extra)
        with open(f"{self.dir}/sessions/{p.pid}.json", "w") as f:
            json.dump(d, f)
        if transcript:
            with open(f"{self.dir}/projects/p/{sid}.jsonl", "w") as f:
                ts = datetime.fromtimestamp(started, timezone.utc).isoformat()
                f.write(f'{{"type":"user","timestamp":"{ts}","message":{{"content":"hi"}}}}\n'
                        '{"type":"assistant","message":{"model":"claude-sonnet-5-5","usage":{"input_tokens":42}}}\n')
        return p.pid

    def rows(self):
        return {r.pid: r for r in overseer.claude_rows()}

    def test_stale_console_and_idle_job(self):
        # the console parked job 94cea380, which is gone; it now views the job 3d1a01bc started after it
        console = self.session("interactive", "b67ac192-x", parkedJobId="94cea380")
        job = self.session("bg", "f14b865f-x", started=1020, transcript=True, jobId="3d1a01bc")
        rows = self.rows()
        self.assertEqual(list(rows), [job])
        self.assertEqual((rows[job].focus_pid, rows[job].model, rows[job].turns), (console, "sonnet-5-5", 1))

    def test_job_id_differs_from_session_id(self):
        console = self.session("interactive", "863299db-x", parkedJobId="6b47ceb6")
        job = self.session("bg", "82ef89bd-x", started=1020, transcript=True, jobId="6b47ceb6")
        self.assertEqual({p: r.focus_pid for p, r in self.rows().items()}, {job: console})

    def test_two_stale_consoles_one_folder_link_nothing(self):
        a = self.session("interactive", "aaaa-x", parkedJobId="dead0001")
        b = self.session("interactive", "bbbb-x", parkedJobId="dead0002")
        self.session("bg", "cccc-x", started=1020, transcript=True, jobId="cccc0001")
        self.assertEqual(sorted(self.rows()), sorted([a, b]))  # the idle unlinked job is dropped, both consoles stay

    def test_console_without_parked_job_is_not_linked(self):
        plain = self.session("interactive", "aaaa-x")
        stale = self.session("interactive", "bbbb-x", parkedJobId="dead0001")
        job = self.session("bg", "cccc-x", started=1020, transcript=True, jobId="cccc0001")
        rows = self.rows()
        self.assertEqual(sorted(rows), sorted([plain, job]))
        self.assertEqual(rows[job].focus_pid, stale)

    def test_job_older_than_the_stale_console_is_not_linked(self):
        stale = self.session("interactive", "bbbb-x", started=2000, parkedJobId="dead0001")
        self.session("bg", "cccc-x", started=1000, transcript=True, jobId="cccc0001")
        self.assertEqual(list(self.rows()), [stale])

    def transcript_file(self, sid, *lines):
        with open(f"{self.dir}/projects/p/{sid}.jsonl", "w") as f:
            f.write("".join(lines))

    def test_shell_status_after_a_finished_turn_is_not_busy(self):
        # the CLI leaves status "shell" behind when a turn ends right after a Bash call: the transcript's last
        # event is the end of that turn, stamped after the status, so the session is idle whatever the file says
        at = datetime.fromtimestamp(6000, timezone.utc).isoformat()
        sid = "eeee-x"
        pid = self.session("interactive", sid, status="shell", statusUpdatedAt=5_000_000)
        self.transcript_file(sid, '{"type":"assistant","message":{"model":"claude-opus-5-5","content":[]}}\n',
                             f'{{"type":"system","subtype":"turn_duration","timestamp":"{at}"}}\n')
        row = self.rows()[pid]
        self.assertFalse(row.busy)
        self.assertEqual((row.model, row.note), ("opus-5-5", ""))

    def test_a_prompt_sent_after_the_turn_ended_is_busy(self):
        at = datetime.fromtimestamp(5000, timezone.utc).isoformat()
        sid = "ffff-x"
        pid = self.session("interactive", sid, status="busy", statusUpdatedAt=6_000_000)
        self.transcript_file(sid, f'{{"type":"system","subtype":"away_summary","timestamp":"{at}"}}\n')
        self.assertTrue(self.rows()[pid].busy)  # the status is newer than that end: a new turn is running

    def test_a_bash_call_in_flight_is_busy(self):
        sid = "gggg-x"
        pid = self.session("interactive", sid, status="shell", statusUpdatedAt=5_000_000)
        self.transcript_file(sid, '{"type":"assistant","message":{"model":"claude-opus-5-5","content":'
                                  '[{"type":"tool_use","name":"Bash","input":{}}]}}\n')
        self.assertTrue(self.rows()[pid].busy)  # the last event is that call, not the end of a turn

    def test_a_local_command_keeps_the_idle_age(self):
        # /status sends nothing to the model but bumps statusUpdatedAt
        at = datetime.fromtimestamp(5000, timezone.utc).isoformat()
        sid = "hhhh-x"
        pid = self.session("interactive", sid, statusUpdatedAt=9_000_000)
        self.transcript_file(sid, f'{{"type":"assistant","timestamp":"{at}",'
                                  '"message":{"model":"claude-opus-5-5","content":[]}}\n')
        self.assertEqual(self.rows()[pid].since, 5000)

    def daemon(self, counts, attaches):
        """roster.json with {job id: message count}, and attach-journal entries [(console pid, epoch, count)]."""
        os.makedirs(f"{self.dir}/daemon/attach-journal")
        workers = {j: {"firedInteractiveMarks": [{"kind": "content_paint", "msgsInJsonl": n}]} for j, n in counts.items()}
        with open(f"{self.dir}/daemon/roster.json", "w") as f:
            json.dump({"workers": workers}, f)
        for i, (pid, at, n) in enumerate(attaches):
            with open(f"{self.dir}/daemon/attach-journal/g{i}.json", "w") as f:
                json.dump({"pid": pid, "procStart": str(overseer.proc_stat(pid)[2]), "startedAtEpochMs": at * 1000,
                           "msgsInJsonl": n}, f)

    def test_job_moved_to_another_console(self):
        # parked in console A, then attached in console B from the session list: neither pid file changes,
        # A stays on the list (no session), B still names its own earlier job
        a = self.session("interactive", "aaaa-x", parkedJobId="cccc0001")
        b = self.session("interactive", "bbbb-x", started=1500, parkedJobId="dddd0001")
        job = self.session("bg", "cccc-x", started=1020, transcript=True, jobId="cccc0001")
        other = self.session("bg", "dddd-x", started=1600, transcript=True, jobId="dddd0001")
        self.daemon({"cccc0001": 90, "dddd0001": 27}, [(a, 1030, 90), (b, 1700, 90)])
        rows = self.rows()
        self.assertEqual(list(rows), [job])  # B's earlier job is idle and shown nowhere: dropped
        self.assertEqual(rows[job].focus_pid, b)
        self.assertNotIn(other, rows)

    def test_attach_with_an_ambiguous_count_guesses_nothing(self):
        a = self.session("interactive", "aaaa-x", parkedJobId="cccc0001")
        b = self.session("interactive", "bbbb-x", started=1500)
        job = self.session("bg", "cccc-x", started=1020, transcript=True, jobId="cccc0001")
        self.session("bg", "dddd-x", started=1600, transcript=True, jobId="dddd0001")
        self.daemon({"cccc0001": 90, "dddd0001": 90}, [(b, 1700, 90)])
        rows = self.rows()
        self.assertEqual(rows[job].focus_pid, a)  # B's attach can't be told apart: the pid files rule
        self.assertIn(b, rows)


class SparkAndGit(unittest.TestCase):
    def setUp(self):
        self.old_history = dict(overseer.HISTORY)
        self.addCleanup(lambda: (overseer.HISTORY.clear(), overseer.HISTORY.update(self.old_history)))
        overseer.HISTORY.clear()
        self.old_git = dict(overseer._GIT)
        self.addCleanup(lambda: (overseer._GIT.clear(), overseer._GIT.update(self.old_git)))
        overseer._GIT.clear()

    def test_spark_values(self):
        r = row(pid=7, started=5.0)
        step = overseer.SPARK_SECS / 4  # 4 slots of 450 s
        now = step * 1000 + 10
        overseer.HISTORY[tuple(overseer.row_key(r))] = [
            (step * 997 + 5, 100, False), (step * 998 + 5, 200, True), (step * 1000 + 5, 600, True)]
        self.assertEqual(overseer.spark_values(r, 4, now), [0, 0.5, 0, 1.0])
        self.assertEqual(overseer.spark_values(row(pid=8), 4, now), [0, 0, 0, 0])  # no history

    def test_git_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(overseer.git_branch(os.path.join(tmp, "nowhere")), "")
            repo = os.path.join(tmp, "repo")
            os.mkdir(repo)
            git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
            Path(repo, "a.txt").write_text("1\n")
            subprocess.run([*git, "add", "a.txt"], check=True)
            subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
            now = time.time()
            self.assertEqual(overseer.git_branch(repo, now), "main")
            Path(repo, "a.txt").write_text("2\n")
            self.assertEqual(overseer.git_branch(repo, now + 1), "main")  # cached for a minute
            self.assertEqual(overseer.git_branch(repo, now + 120), "main*")


class ProcTable(unittest.TestCase):
    def test_table_has_this_process(self):
        ppid, tty, start, _comm, cmd = overseer.proc_table()[os.getpid()]
        self.assertEqual(ppid, os.getppid())
        self.assertEqual((tty, start), overseer.proc_stat(os.getpid())[1:])
        self.assertIn(b"python", cmd.split(b"\0")[0])

    def test_tool_running_uses_the_table(self):
        table = {1: (0, 0, 0, "a", b"hermes"), 2: (1, 0, 0, "b", b"python multiprocessing.spawn"),
                 3: (2, 0, 0, "c", b"sleep 5"), 4: (9, 0, 0, "d", b"other")}
        self.assertTrue(overseer.tool_running(1, table))  # a grandchild that is a real command
        del table[3]
        self.assertFalse(overseer.tool_running(1, table))  # only the idle worker is left

    def test_table_is_kept_only_during_a_collection(self):
        with overseer.collecting():
            first = overseer.procs()
            self.assertIs(overseer.procs(), first)
        self.assertIsNone(overseer._PROCS)
        self.assertIsNot(overseer.procs(), first)

    def test_start_time_does_not_move(self):
        """A row with nothing else to date it keys on its process's start: the same number every refresh."""
        first = overseer.proc_start_epoch(os.getpid())
        time.sleep(0.05)
        self.assertEqual(overseer.proc_start_epoch(os.getpid()), first)
        self.assertLess(time.time() - 3600, first)  # this test process started moments ago: an epoch
        self.assertLessEqual(first, time.time() + 1)  # btime is whole seconds: up to one early, never late
        self.assertIsNone(overseer.proc_start_epoch(2 ** 22 + 1))  # above the largest pid Linux hands out


class HermesSessions(unittest.TestCase):
    """Which processes are Hermes CLI sessions, and which session each one works on."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "state.db")
        t = self.t = 1_000_000.0
        con = sqlite3.connect(self.db)  # the real schema has no `created_source` column
        con.execute("CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL, cwd TEXT, title TEXT, "
                    "model TEXT, model_config TEXT)")
        con.execute("CREATE TABLE messages (session_id TEXT, timestamp REAL, role TEXT, tool_calls TEXT)")
        for sid, source, cwd, born in (("cli1", "cli", "/w", t),
                                       ("cli2", "cli", "/w", t + 600),
                                       ("cron1", "cron", None, t)):
            con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,NULL)", (sid, source, born, cwd, sid, "m"))
            con.execute("INSERT INTO messages VALUES (?,?,'user',NULL)", (sid, born + 5))
        con.commit()
        con.close()

    def test_launcher_styles(self):
        self.assertTrue(overseer.hermes_launcher([b"/p/venv/bin/python", b"/p/venv/bin/hermes"]))
        self.assertTrue(overseer.hermes_launcher([b"/p/venv/bin/python", b"-m", b"hermes_cli.main"]))
        self.assertFalse(overseer.hermes_launcher([b"/p/venv/bin/python", b"/p/venv/bin/hermes-agent"]))

    def test_a_missing_column_does_not_hide_the_sessions(self):
        self.assertEqual(overseer.hermes_assign(self.db, [(42, self.t + 1, "/w")]), {42: "cli1"})

    def test_two_clis_in_one_folder_take_their_own_session(self):
        self.assertEqual(overseer.hermes_assign(self.db, [(1, self.t + 1, "/w"), (2, self.t + 601, "/w")]),
                         {1: "cli1", 2: "cli2"})

    def test_cron_sessions_are_not_a_terminal(self):
        self.assertNotIn("cron1", overseer.hermes_assign(self.db, [(7, self.t + 1, "/elsewhere")]).values())


class HermesDesktop(unittest.TestCase):
    """Conversations of the Hermes desktop app, read from each profile's state.db."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.makedirs(os.path.join(self.tmp.name, "profiles", "def"))
        self.t = time.time()
        con = sqlite3.connect(os.path.join(self.tmp.name, "profiles", "def", "state.db"))
        con.execute("CREATE TABLE sessions (id TEXT, source TEXT, created_source TEXT, title TEXT, model TEXT, "
                    "cwd TEXT, started_at REAL, last_activity_at REAL, model_config TEXT, ended_at REAL, "
                    "end_reason TEXT, archived INTEGER DEFAULT 0, hidden INTEGER DEFAULT 0)")
        con.execute("CREATE TABLE messages (session_id TEXT, timestamp REAL, role TEXT, tool_calls TEXT)")
        for sid, ended, reason in (("open", None, None),
                                   ("reaped", self.t - 60, "ws_orphan_reap"),
                                   ("closed", self.t - 60, "cli_close"),
                                   ("superseded", self.t - 60, "superseded_by_resume")):
            con.execute("INSERT INTO sessions (id, source, created_source, title, started_at, ended_at, end_reason) "
                        "VALUES (?, 'local', 'desktop', ?, ?, ?, ?)", (sid, sid, self.t - 900, ended, reason))
            con.execute("INSERT INTO messages VALUES (?, ?, 'assistant', NULL)", (sid, self.t - 420))
        con.commit()
        con.close()

    def rows(self):
        with mock.patch.object(overseer, "HERMES_DIR", self.tmp.name), \
                mock.patch.object(overseer, "electron_app", return_value=77), \
                mock.patch.object(overseer, "proc_start_epoch", return_value=self.t - 3600):
            return overseer.hermes_desktop_rows()

    def test_a_session_left_without_viewer_stays_on_the_board(self):
        """After 5 minutes with no window on it, Hermes stamps a desktop session ended 'ws_orphan_reap',
        and reopens it at the next message: it is still open for the user, the row must not blink out."""
        self.assertEqual(sorted(r.name for r in self.rows()), ["def · open", "def · reaped"])


class Wayland(unittest.TestCase):
    """Session detection, the XWayland re-exec, and the window raiser: no display server is touched."""

    ENV: ClassVar[dict] = {"XDG_CURRENT_DESKTOP": "ubuntu:GNOME", "XDG_SESSION_TYPE": "wayland",
                           "WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Path(self.tmp.name, "X0").touch()  # the X socket of DISPLAY=:0
        patches = [mock.patch.dict(os.environ, self.ENV, clear=True),
                   mock.patch.object(overseer, "X11_SOCKETS", (self.tmp.name,)),
                   mock.patch.object(overseer, "ancestors", lambda pid: [pid, pid + 1])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_display_names(self):
        self.assertTrue(overseer.display_is_x11(":0"))
        self.assertTrue(overseer.display_is_x11(":10.0"))
        self.assertFalse(overseer.display_is_x11("wayland-0"))
        self.assertFalse(overseer.display_is_x11(""))

    def test_compositor(self):
        self.assertEqual(overseer.compositor(), "gnome")
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}):
            self.assertEqual(overseer.compositor(), "kde")
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "", "SWAYSOCK": "/run/s"}):
            self.assertEqual(overseer.compositor(), "sway")
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "", "HYPRLAND_INSTANCE_SIGNATURE": "x"}):
            self.assertEqual(overseer.compositor(), "hyprland")
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "X-Cinnamon"}):
            self.assertEqual(overseer.compositor(), "")

    def test_x11_display(self):
        self.assertEqual(overseer.x11_display(), ":0")
        with mock.patch.dict(os.environ, {"DISPLAY": ":7"}):
            self.assertIsNone(overseer.x11_display())  # no socket for :7
        with mock.patch.dict(os.environ, {"DISPLAY": ""}):
            self.assertIsNone(overseer.x11_display())

    def test_use_xwayland_reexecs_once(self):
        with mock.patch.object(overseer.os, "execve") as ex:
            overseer.use_xwayland()
        ex.assert_called_once()
        executable, argv, env = ex.call_args[0]
        self.assertEqual((executable, argv[1:]), (sys.executable, sys.argv))  # same command, new backend
        self.assertEqual(env["GDK_BACKEND"], "x11")
        self.assertEqual(env[overseer.XWAYLAND_MARK], "1")

    def test_use_xwayland_leaves_x11_and_the_opting_out_alone(self):
        cases = [{"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": ""},  # plain X11 session
                 {"OVERSEER_BACKEND": "wayland"},  # asked to stay on Wayland
                 {"GDK_BACKEND": "wayland"},  # backend already chosen by hand
                 {overseer.XWAYLAND_MARK: "1"}]  # already re-exec'd
        for extra in cases:
            with mock.patch.dict(os.environ, extra), mock.patch.object(overseer.os, "execve") as ex:
                overseer.use_xwayland()
            ex.assert_not_called()
        with mock.patch.dict(os.environ, {"DISPLAY": ":7"}), mock.patch.object(overseer.os, "execve") as ex:
            overseer.use_xwayland()  # no XWayland: nothing to re-exec into
        ex.assert_not_called()

    def test_raise_asks_the_extension_when_it_is_there(self):
        with mock.patch.object(overseer, "x11_display", lambda: None), \
                mock.patch.object(overseer, "dbus_has", lambda service: True), \
                mock.patch.object(overseer, "gdbus", lambda *a: "(false,)"):
            self.assertEqual(overseer.raise_window(1).status, "no window found")
        with mock.patch.object(overseer, "x11_display", lambda: None), \
                mock.patch.object(overseer, "dbus_has", lambda service: True), \
                mock.patch.object(overseer, "gdbus", lambda *a: "(true,)"):
            self.assertEqual(overseer.raise_window(1).status, "ok (app window)")

    def test_raise_says_what_to_install_without_the_extension(self):
        with mock.patch.object(overseer, "x11_display", lambda: None), \
                mock.patch.object(overseer, "dbus_has", lambda service: False), \
                mock.patch.object(overseer, "extension_installed", lambda: False):
            self.assertEqual(overseer.raise_window(1).status, "needs GNOME extension")
        with mock.patch.object(overseer, "x11_display", lambda: None), \
                mock.patch.object(overseer, "dbus_has", lambda service: False), \
                mock.patch.object(overseer, "extension_installed", lambda: True):
            self.assertEqual(overseer.raise_window(1).status, "extension: log out")  # installed, not loaded
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "X-Cinnamon"}), \
                mock.patch.object(overseer, "x11_display", lambda: None):
            self.assertEqual(overseer.raise_window(1).status, "no focus helper")

    def test_raise_names_the_window_to_a_known_extension(self):
        # One process can own several windows (every GNOME Terminal window, a single-instance kitty):
        # the extension needs the window, and it is the only side that can count them.
        with mock.patch.object(overseer, "x11_display", lambda: None), \
                mock.patch.object(overseer, "dbus_has", lambda service: True), \
                mock.patch.object(overseer, "gdbus", mock.Mock(return_value="(true, 1, 3)")) as call:
            self.assertEqual(overseer.raise_window(1, "hermes", 1).status, "ok (win 2/3)")
        self.assertEqual(call.call_args[0][-3:], ("1", "hermes", "1"))
        self.assertTrue(call.call_args[0][2].endswith("ActivateByPid"))

    def test_an_extension_from_before_the_window_arguments_still_raises(self):
        gdbus = mock.Mock(side_effect=[None, "(true,)"])
        with mock.patch.object(overseer, "x11_display", lambda: None), \
                mock.patch.object(overseer, "dbus_has", lambda service: True), \
                mock.patch.object(overseer, "gdbus", gdbus):
            self.assertEqual(overseer.raise_window(1).status, "ok (app window)")
        # The window arguments are tried first; one pid in and one boolean out is what an older extension
        # knows, and it is asked only once the first call came back empty.
        self.assertEqual([c[0][-1] for c in gdbus.call_args_list], ["-1", "1"])

    def test_statuses_fit_the_title_bar(self):
        # The title bar shows ~22 characters: a longer status would be cut in the middle of a word.
        for text in [*overseer.STATUS_HELP, "no window found", "ok (app window)", "ok (kitty tab)"]:
            self.assertLessEqual(len(text), 22, text)
        self.assertTrue(all(len(v) > len(k) for k, v in overseer.STATUS_HELP.items()))  # the tooltip says more

    def test_the_extension_is_found_under_either_name(self):
        # The name changed with version 2: a board and an extension installed at different times still
        # have to meet, so both are asked for in the same order every time.
        with mock.patch.object(overseer, "dbus_has", lambda service: True):
            self.assertEqual(overseer.focus_service(), overseer.FOCUS_SERVICES[0])
        with mock.patch.object(overseer, "dbus_has", lambda service: service == "org.overseer.Focus"):
            self.assertEqual(overseer.focus_service(), "org.overseer.Focus")  # the first version's name
        with mock.patch.object(overseer, "dbus_has", lambda service: False):
            self.assertEqual(overseer.focus_service(), "")

    def test_an_extension_without_a_version_reads_as_one(self):
        with mock.patch.object(overseer, "gdbus", lambda *a: None):
            self.assertEqual(overseer.extension_api("org.overseer.Focus"), 0)  # installed before it existed
        # The version method answers a `u`: gdbus prints the type, and this is what it really looks like.
        with mock.patch.object(overseer, "gdbus", lambda *a: "(uint32 2,)"):
            self.assertEqual(overseer.extension_api("io.github.aiverflow.OverseerFocus"), 2)

    def test_the_window_list_comes_from_the_extension(self):
        gdbus = mock.Mock(side_effect=["(uint32 2,)", "(3, ['hermes', 'zsh', 'hermes']) "])
        with mock.patch.object(overseer, "dbus_has", lambda service: True), \
                mock.patch.object(overseer, "gdbus", gdbus):
            self.assertEqual(overseer.list_windows(225122), (3, ["hermes", "zsh", "hermes"]))
        self.assertTrue(gdbus.call_args_list[1][0][2].endswith("ListWindows"))

    def test_no_window_list_from_an_older_extension(self):
        with mock.patch.object(overseer, "dbus_has", lambda service: True), \
                mock.patch.object(overseer, "gdbus", lambda *a: None):
            self.assertIsNone(overseer.list_windows(225122))  # the menu is simply not offered
        with mock.patch.object(overseer, "dbus_has", lambda service: True), \
                mock.patch.object(overseer, "gdbus", mock.Mock(side_effect=["(uint32 2,)", "(0, @as [])"])):
            self.assertEqual(overseer.list_windows(225122), (0, []))  # gdbus marks an empty array

    def test_raise_prefers_the_x_window(self):
        with mock.patch.object(overseer, "x_window", lambda chain: "1234"), \
                mock.patch.object(overseer.subprocess, "run") as run, \
                mock.patch.object(overseer, "dbus_has", lambda service: True):
            self.assertEqual(overseer.raise_window(1).status, "ok (app window)")
        self.assertEqual(run.call_args[0][0], ["xdotool", "windowactivate", "1234"])


KITTY_ENV = {b"KITTY_WINDOW_ID": b"7", b"KITTY_PID": b"4242",
             b"KITTY_LISTEN_ON": b"unix:/tmp/kitty-4242"}


def kitty_os_window(ident, title, pids=(900,)):
    """One OS window of `kitty @ ls`: a tab `title` holding the kitty window `ident`, run by `pids`."""
    return {"id": ident, "tabs": [{"id": ident, "title": title,
                                   "windows": [{"id": ident, "pid": pids[0],
                                                "foreground_processes": [{"pid": p} for p in pids]}]}]}


class Gdbus(unittest.TestCase):
    """An empty argument has to survive the call: gdbus drops it unless the options are ended with `--`."""

    def call(self, stdout, returncode=0):
        done = subprocess.CompletedProcess([], returncode, stdout, "")
        with mock.patch.object(overseer.subprocess, "run", return_value=done) as run:
            self.out = overseer.gdbus("org.overseer.Focus", "/org/overseer/Focus",
                                      "org.overseer.Focus1.ActivateByPid", "1234", "", "-1")
        return run.call_args[0][0]

    def test_the_arguments_follow_the_end_of_the_options(self):
        # Without the `--`, gdbus answers "Usage:" for the empty window hint of every non-kitty raise,
        # which is why a click raised no window at all on Wayland.
        argv = self.call("(true, 0, 1)\n")
        self.assertEqual(argv[argv.index("--") + 1:], ["1234", "", "-1"])
        self.assertEqual(self.out, "(true, 0, 1)")

    def test_a_failing_call_is_none(self):
        self.call("", returncode=1)
        self.assertIsNone(self.out)

    def test_an_integer_is_read_through_the_type_gdbus_prints(self):
        # gdbus puts the D-Bus type in front of a 32- or 64-bit integer. Reading only "(2,)" made the
        # version-2 extension answer version 0, so its window list was never asked for.
        self.assertEqual(overseer.gdbus_int("(uint32 2,)"), 2)   # `u`, what Version answers
        self.assertEqual(overseer.gdbus_int("(int64 1234,)"), 1234)  # `x`, what Konsole answers
        self.assertEqual(overseer.gdbus_int("(2,)"), 2)         # what a test's mock used to say
        self.assertEqual(overseer.gdbus_int("(int32 -1,)"), -1)
        self.assertIsNone(overseer.gdbus_int("Usage:"))
        self.assertIsNone(overseer.gdbus_int(None))


class Kitty(unittest.TestCase):
    """kitty remote control: it is the only terminal that knows which tab holds which process."""

    def setUp(self):
        patches = [mock.patch.object(overseer, "environ", lambda pid: KITTY_ENV),
                   mock.patch.object(overseer, "ancestors", lambda pid: [pid, pid + 100]),
                   mock.patch.object(overseer.shutil, "which", lambda tool: "/usr/bin/kitty"),
                   mock.patch.object(overseer, "kitty_ls", lambda *a: [kitty_os_window(7, "hermes")])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_the_inherited_window_id_selects_the_tab(self):
        with mock.patch.object(overseer.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(overseer.focus_kitty(900), (4242, "ok (kitty tab)", 0, "hermes"))
        self.assertEqual(run.call_args[0][0],
                         ["/usr/bin/kitty", "@", "--to", "unix:/tmp/kitty-4242",
                          "focus-window", "--match", "id:7"])

    def test_a_moved_session_is_found_by_pid(self):
        with mock.patch.object(overseer, "kitty_ls",
                               lambda *a: [kitty_os_window(5, "gone", pids=(901,)),
                                           kitty_os_window(9, "shell", pids=(1000,))]), \
                mock.patch.object(overseer.subprocess, "run") as run:
            run.side_effect = [mock.Mock(returncode=c) for c in (1, 1, 0)]
            self.assertEqual(overseer.focus_kitty(900), (4242, "ok (kitty tab)", 1, "shell"))
        self.assertEqual([c[0][0][-1] for c in run.call_args_list], ["id:7", "pid:900", "pid:1000"])

    def test_the_os_window_is_found_before_the_tab_is_switched(self):
        # kitty focuses the tab but cannot bring another of its own OS windows to the front: only the
        # compositor can, and every OS window of one kitty process shares a pid, so it needs the ordinal.
        tree = [kitty_os_window(1, "hermes", pids=(801,)), kitty_os_window(2, "theo@carb:~", pids=(802,)),
                kitty_os_window(3, "tmux", pids=(803,)), kitty_os_window(4, "hermes", pids=(900,))]
        with mock.patch.object(overseer, "kitty_ls", lambda *a: tree), \
                mock.patch.object(overseer.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(overseer.focus_kitty(900), (4242, "ok (kitty tab)", 3, "hermes"))
        self.assertEqual(run.call_args_list[0][0][0][-1], "id:7")  # ls first, then the tab

    def test_not_in_kitty_and_kitty_without_remote_control(self):
        with mock.patch.object(overseer, "environ", lambda pid: {}):
            self.assertEqual(overseer.focus_kitty(900), (900, None, -1, ""))  # not in kitty: leave pid alone
        with mock.patch.object(overseer, "environ", lambda pid: {b"KITTY_WINDOW_ID": b"7"}):
            self.assertEqual(overseer.focus_kitty(900), (900, "needs kitty r-c", -1, ""))

    def test_a_click_switches_the_tab_then_raises_the_window(self):
        with mock.patch.object(overseer, "focus_herdr", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_tmux", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_kitty", lambda pid: (4242, "ok (kitty tab)", 3, "hermes")), \
                mock.patch.object(overseer, "raise_window",
                                  return_value=overseer.Raise("ok (app window)")) as raised:
            self.assertEqual(overseer.focus_session(900).status, "ok (kitty tab)")
        # the kitty process, not the session: that is its window, and the third of them at that
        raised.assert_called_once_with(4242, "hermes", 3)

    def test_a_tab_switched_but_window_unraised_says_so(self):
        with mock.patch.object(overseer, "focus_herdr", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_tmux", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_kitty", lambda pid: (4242, "ok (kitty tab)", 3, "hermes")), \
                mock.patch.object(overseer, "raise_window",
                                  return_value=overseer.Raise("no window found")):
            self.assertEqual(overseer.focus_session(900).status, "tab selected, no raise")

    def test_kitty_without_remote_control_reports_instead_of_raising_alone(self):
        with mock.patch.object(overseer, "focus_herdr", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_tmux", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_kitty", lambda pid: (4242, "needs kitty r-c", -1, "")), \
                mock.patch.object(overseer, "raise_window") as raised:
            self.assertEqual(overseer.focus_session(900).status, "needs kitty r-c")
        raised.assert_called_once()  # the window still comes up front


class GnomeTerminal(unittest.TestCase):
    """GNOME Terminal keeps every tab inside one window: a click raises the window and cannot pick the tab."""

    SCREEN: ClassVar[dict] = {b"GNOME_TERMINAL_SCREEN": b"/org/gnome/Terminal/screen/abc"}

    def click(self, raised, env):
        with mock.patch.object(overseer, "focus_herdr", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_tmux", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_kitty", lambda pid: (pid, None, -1, "")), \
                mock.patch.object(overseer, "focus_konsole", lambda pid: "not in Konsole"), \
                mock.patch.object(overseer, "environ", lambda pid: env), \
                mock.patch.object(overseer, "raise_window", return_value=overseer.Raise(raised)):
            return overseer.focus_session(900).status

    def test_a_raised_window_is_not_reported_as_the_right_tab(self):
        self.assertEqual(self.click("ok (app window)", self.SCREEN), "window only, no tab")

    def test_the_window_that_came_up_is_named(self):
        # Every GNOME Terminal window belongs to one server process: nothing says which one holds the
        # session, so the click moves to the next window and the title bar says which one it got.
        self.assertEqual(self.click("ok (win 2/2)", self.SCREEN), "win 2/2, no tab")

    def test_a_failed_raise_keeps_its_own_message(self):
        self.assertEqual(self.click("extension: log out", self.SCREEN), "extension: log out")

    def test_another_terminal_keeps_the_plain_window_status(self):
        self.assertEqual(self.click("ok (app window)", {}), "ok (app window)")

    def test_a_multi_window_status_is_documented_for_its_tooltip(self):
        self.assertEqual(overseer.window_only("ok (win 3/4)"), "win 3/4, no tab")
        self.assertEqual(overseer.window_only("no window found"), "window only, no tab")


class WindowChoice(unittest.TestCase):
    """Which window of a multi-window terminal a click should raise.

    One process owns every GNOME Terminal window and nothing outside says which one holds a session,
    so the board remembers the window it found for each session and offers the next one on request.
    """

    def row(self, pid, started, name="s"):
        return overseer.Row(kind="hermes", name=name, cwd="/w", pid=pid, busy=0, since=0, started=started)

    # gnome-terminal-server 50 owns three windows; its tabs run the shells 60, 61, 62 (60 oldest).
    # 61 runs a tmux client (70) attached to session "0": its panes run the sessions 80 and 81.
    TABLE: ClassVar[dict] = {50: (1, 0, 0, b"gnome-terminal-server", b""),
                             62: (50, 3, 300, b"zsh", b""), 60: (50, 1, 100, b"zsh", b""),
                             61: (50, 2, 200, b"zsh", b""), 70: (61, 2, 210, b"tmux: client", b""),
                             80: (90, 7, 400, b"claude", b""), 81: (90, 8, 500, b"hermes", b""),
                             90: (1, 0, 150, b"tmux: server", b""), 1: (0, 0, 0, b"systemd", b"")}

    def ancestors(self, pid):
        chain = []
        while pid in self.TABLE and pid > 1:
            chain.append(pid)
            pid = self.TABLE[pid][0]
        return chain

    def tmux_where(self, pid):
        return ("/sock", f"%{pid}", 70, None) if pid in (80, 81) else None

    def patched(self):
        return (mock.patch.object(overseer, "ancestors", self.ancestors),
                mock.patch.object(overseer, "tmux_where", self.tmux_where),
                mock.patch.object(overseer, "environ", lambda pid: {}),
                mock.patch.object(overseer, "proc_start_epoch", lambda pid: 1000.0 + pid))

    def test_every_pane_of_one_tmux_session_sits_in_the_tab_of_its_client(self):
        p = self.patched()
        with p[0], p[1], p[2], p[3]:
            self.assertEqual(overseer.tab_of(80, self.TABLE), (50, 61))
            self.assertEqual(overseer.tab_of(81, self.TABLE), (50, 61))  # the same tab: the same window
            self.assertEqual(overseer.tab_of(70, self.TABLE), (50, 61))

    def test_a_session_outside_tmux_sits_in_its_own_tab(self):
        self.TABLE = {**WindowChoice.TABLE, 95: (62, 3, 350, b"claude", b"")}  # this test's own table
        p = self.patched()
        with p[0], p[1], p[2], p[3]:
            self.assertEqual(overseer.tab_of(95, self.TABLE), (50, 62))

    def test_a_tmux_session_nobody_attached_has_no_tab(self):
        with mock.patch.object(overseer, "tmux_where", lambda pid: ("/sock", "%1", None, "not attached")), \
                mock.patch.object(overseer, "environ", lambda pid: {}):
            self.assertIsNone(overseer.tab_of(80, self.TABLE))

    def test_the_oldest_tab_of_a_terminal_is_in_the_first_window(self):
        self.assertEqual(overseer.window_guess(50, 60, self.TABLE), 0)  # creation order, not table order
        self.assertEqual(overseer.window_guess(50, 61, self.TABLE), 1)
        self.assertEqual(overseer.window_guess(50, 62, self.TABLE), 2)
        self.assertEqual(overseer.window_guess(50, 99, self.TABLE), -1)  # not one of its tabs: no idea

    def test_the_panes_of_one_tmux_session_ask_for_one_window(self):
        """The bug: the two panes of one tmux session learned two windows, and a click on a Claude row
        raised the window of another tmux session, running Hermes."""
        claude, hermes = self.row(80, 1.0, "claude"), self.row(81, 2.0, "hermes")
        p = self.patched()
        with p[0], p[1], p[2], p[3], mock.patch.object(overseer, "procs", lambda: self.TABLE):
            key, asked = overseer.window_to_ask(claude, {})
            self.assertEqual((key, asked), (("tab", 61, 1061.0), 1))
            self.assertEqual(overseer.window_to_ask(hermes, {}), (key, 1))
            learned = {key: (2, 3)}  # the user named the third window for that tab
            self.assertEqual(overseer.window_to_ask(claude, learned), (key, 2))
            self.assertEqual(overseer.window_to_ask(hermes, learned), (key, 2))

    def test_next_window_steps_from_what_a_click_would_ask(self):
        r = self.row(80, 1.0)
        p = self.patched()
        with p[0], p[1], p[2], p[3], mock.patch.object(overseer, "procs", lambda: self.TABLE):
            key = ("tab", 61, 1061.0)
            self.assertEqual(overseer.window_to_ask(r, {key: (2, 3)}, advance=True), (key, 0))  # wraps
            self.assertEqual(overseer.window_to_ask(r, {}, advance=True, count_of=lambda o: (3, [])), (key, 2))
            self.assertEqual(overseer.window_to_ask(r, {}, advance=True, count_of=lambda o: None), (key, -1))

    def test_a_desktop_row_asks_for_no_window(self):
        r = self.row(80, 1.0)
        r.url = "claude://x"
        self.assertEqual(overseer.window_to_ask(r, {}), (None, -1))

    def test_only_a_window_named_in_the_menu_is_learned(self):
        key, learned = ("tab", 61, 5.0), {}
        self.assertFalse(overseer.learn_window(learned, key, overseer.Raise("ok (win 3/3)", 2, 3), named=False))
        self.assertEqual(learned, {})  # a guess that came up is still only a guess
        self.assertTrue(overseer.learn_window(learned, key, overseer.Raise("ok (win 2/3)", 1, 3), named=True))
        self.assertEqual(learned, {key: (1, 3)})
        self.assertFalse(overseer.learn_window(learned, key, overseer.Raise("ok (win 1/3)", 0, 3), named=False))
        self.assertEqual(learned, {key: (1, 3)})  # the helper's own pick does not overwrite it
        self.assertTrue(overseer.learn_window(learned, key, overseer.Raise("ok (win 2/4)", 1, 4), named=False))
        self.assertEqual(learned, {})  # a window opened: the numbers moved
        self.assertFalse(overseer.learn_window(learned, None, overseer.Raise("ok", 0, 3), named=True))

    def test_the_terminal_process_is_the_first_ancestor_with_another_tty(self):
        table = {100: (1, 5, 0, b"hermes", b""),  # the session, on /dev/pts/5
                 101: (100, 5, 0, b"bash", b""),  # its shell, same terminal
                 102: (101, 0, 0, b"gnome-terminal-server", b""),  # the terminal itself: no tty
                 1: (0, 0, 0, b"systemd", b"")}
        with mock.patch.object(overseer, "procs", lambda: table), \
                mock.patch.object(overseer, "ancestors", lambda pid: [100, 101, 102, 1]):
            self.assertEqual(overseer.window_pid(100), 102)

    def test_a_click_asks_for_the_window_it_learned(self):
        self.assertEqual(overseer.next_ordinal((1, 4)), 1)  # learned: raised again, never cycled by itself
        self.assertEqual(overseer.next_ordinal((3, 4), advance=True), 0)  # "next window" wraps at the last
        self.assertEqual(overseer.next_ordinal((0, 2), advance=True), 1)
        self.assertEqual(overseer.next_ordinal(None), -1)  # nothing learned: the helper chooses
        self.assertEqual(overseer.next_ordinal(None, guess=2), 2)

    def test_the_window_menu_names_one_line_per_window(self):
        self.assertEqual(overseer.window_labels(2), [("    window 1/2", ""), ("    window 2/2", "")])
        self.assertEqual(overseer.window_labels(3, known=1, titles=["a", "b", "c"]),
                         [("    window 1/3", "a"), ("✓ window 2/3", "b"), ("    window 3/3", "c")])
        # a terminal that titles none of them, or fewer titles than windows: the lines still stand
        self.assertEqual(overseer.window_labels(3, titles=["only"]),
                         [("    window 1/3", "only"), ("    window 2/3", ""), ("    window 3/3", "")])

    def test_a_click_asks_for_the_window_it_was_given(self):
        seen = []

        def focus_session(pid, window_ordinal=-1, probe=True):
            seen.append((pid, window_ordinal, probe))
            return overseer.Raise("ok")

        r = self.row(10, 1000.0)
        r.focus_pid = 12  # a background session: its terminal is another process
        with mock.patch.object(overseer, "focus_session", focus_session):
            self.assertEqual(overseer.focus_row(r, 1).status, "ok")
            overseer.focus_row(r, 2, probe=False)  # named in the menu: not asked of the terminal again
        self.assertEqual(seen, [(12, 1, True), (12, 2, False)])

    def test_the_window_named_by_the_gui_survives_the_kitty_check(self):
        # focus_kitty() answers four values even when the session is not in kitty: they used to
        # overwrite the window the GUI had chosen, so every click fell back to the helper's own choice.
        with mock.patch.object(overseer, "focus_herdr", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_tmux", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_kitty", lambda pid: (pid, None, -1, "")), \
                mock.patch.object(overseer, "focus_konsole", lambda pid: "not in Konsole"), \
                mock.patch.object(overseer, "terminal_without_tabs", lambda pid: False), \
                mock.patch.object(overseer, "raise_window",
                                  lambda pid, hint="", ordinal=-1: overseer.Raise(f"ord={ordinal}")):
            self.assertEqual(overseer.focus_session(901, 2).status, "ord=2")

    def test_kitty_names_its_own_window(self):
        seen = []

        def raise_window(pid, hint="", ordinal=-1):
            seen.append((hint, ordinal))
            return overseer.Raise("ok (app window)")

        with mock.patch.object(overseer, "focus_herdr", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_tmux", lambda pid: (pid, None)), \
                mock.patch.object(overseer, "focus_kitty", lambda pid: (pid, "ok (kitty tab)", 1, "tab title")), \
                mock.patch.object(overseer, "raise_window", raise_window):
            self.assertEqual(overseer.focus_session(901, 3).status, "ok (kitty tab)")
        self.assertEqual(seen, [("tab title", 1)])  # kitty's window, not the GUI's guess

    def raise_with(self, answers, ordinal=-1):
        seen = []

        def activate(pid, hint="", given=-1, service=None):
            seen.append(given)
            return answers[len(seen) - 1]

        with mock.patch.object(overseer, "compositor", lambda: "gnome"), \
                mock.patch.object(overseer, "dbus_has", lambda service: True), \
                mock.patch.object(overseer, "x11_display", lambda: None), \
                mock.patch.object(overseer, "wayland", lambda: True), \
                mock.patch.object(overseer, "x_window", lambda chain: None), \
                mock.patch.object(overseer, "activate_by_pid", activate):
            return overseer.raise_window(901, "", ordinal), seen

    def test_the_window_asked_for_is_the_window_raised(self):
        raised, seen = self.raise_with([(True, 1, 4)], ordinal=1)
        self.assertEqual((raised.status, raised.index, raised.count, seen), ("ok (win 2/4)", 1, 4, [1]))

    def test_a_failed_raise_names_no_window(self):
        raised, _ = self.raise_with([(False, -1, 0)])
        self.assertEqual((raised.status, raised.index, raised.count), ("no window found", -1, 0))


class ForgetGoneClicks(unittest.TestCase):
    """The click records have to follow the rows: a session that finished leaves nothing behind."""

    def test_a_click_record_goes_with_its_row(self):
        seen = {"a": 1.0, "b": 2.0, "c": 3.0}
        overseer.forget_gone_clicks(seen, {"b"})
        self.assertEqual(seen, {"b": 2.0})

    def test_no_rows_clears_the_table(self):
        seen = {"a": 1.0}
        overseer.forget_gone_clicks(seen, set())
        self.assertEqual(seen, {})


class RepeatClick(unittest.TestCase):
    """A double click on a row must focus once: the second jump could raise another window."""

    def setUp(self):
        self.seen = {}

    def test_the_first_click_is_kept(self):
        self.assertFalse(overseer.repeat_click(self.seen, "row", now=10.0))

    def test_the_second_click_of_a_double_click_is_dropped(self):
        overseer.repeat_click(self.seen, "row", now=10.0)
        self.assertTrue(overseer.repeat_click(self.seen, "row", now=10.15))

    def test_a_click_after_the_window_is_kept(self):
        overseer.repeat_click(self.seen, "row", now=10.0)
        self.assertFalse(overseer.repeat_click(self.seen, "row", now=11.0))

    def test_another_row_is_never_dropped(self):
        overseer.repeat_click(self.seen, "row", now=10.0)
        self.assertFalse(overseer.repeat_click(self.seen, "other row", now=10.1))


class WindowProbe(unittest.TestCase):
    """The window of a multi-window terminal is asked of the terminal: its tab's title is marked, and the
    window bearing the mark is the one. A real pty stands for the tab; a fake list of windows for GNOME."""

    def setUp(self):
        self.master, slave = os.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, slave)
        self.tty = os.ttyname(slave)
        os.set_blocking(self.master, False)

    def written(self):
        out = b""
        while True:
            try:
                out += os.read(self.master, 4096)
            except BlockingIOError:
                return out

    def windows(self, shown_in):
        """Three windows; the one numbered `shown_in` takes whatever title the pty set last."""
        titles = ["one", "two", "three"]

        def listed(_owner):
            seen = re.findall(rb"\033\]2;([^\007]*)\007", self.written())
            if seen and shown_in is not None:
                titles[shown_in] = seen[-1].decode()
            return len(titles), list(titles)
        return listed

    class Tabs:
        """A tab bar on the accessibility bus: tab names, the one selected."""

        def __init__(self, names, selected):
            self.names, self.selected = names, selected

        def get_child_count(self):
            return len(self.names)

        def get_child_at_index(self, k):
            return mock.Mock(get_name=lambda: self.names[k])

        def is_child_selected(self, k):
            return k == self.selected

        def select_child(self, k):
            self.selected = k
            return True

    def test_the_tab_bearing_the_mark_is_selected(self):
        bar = self.Tabs(["python3 overseer.py", "~/w", "overseer-1-2"], selected=0)
        self.assertTrue(overseer.select_marked_tab(50, "overseer-1-2", tab_lists=lambda p: [bar]))
        self.assertEqual(bar.selected, 2)
        self.assertFalse(overseer.select_marked_tab(50, "overseer-1-2", tab_lists=lambda p: [bar]))  # in front
        self.assertFalse(overseer.select_marked_tab(50, "overseer-9-9", tab_lists=lambda p: [bar]))  # none
        self.assertFalse(overseer.select_marked_tab(50, "x", tab_lists=lambda p: []))  # no AT-SPI

    def test_the_window_bearing_the_mark_is_the_one(self):
        self.assertEqual(overseer.probe_window(50, self.tty, windows=self.windows(2)), (2, 3))

    def test_the_title_is_saved_first_and_restored_after(self):
        seen = []

        def listed(owner):
            out = self.written()
            seen.append(out)
            mark = re.search(rb"\033\]2;([^\007]*)\007", out)
            return 2, ["a", mark.group(1).decode() if mark else "b"]
        overseer.probe_window(50, self.tty, windows=listed)
        sent = b"".join(seen) + self.written()
        self.assertTrue(sent.startswith(overseer.TITLE_PUSH))  # saved before the mark is written
        self.assertTrue(sent.endswith(overseer.TITLE_POP))  # and given back once found

    def test_a_tab_nobody_finds_falls_back(self):
        """Nothing bears the mark, and no tab could be selected: the click uses what it learned."""
        with mock.patch.object(overseer, "select_marked_tab", lambda owner, mark: False):
            self.assertIsNone(overseer.probe_window(50, self.tty, timeout=0.2, windows=self.windows(None)))
        self.assertTrue(self.written().endswith(overseer.TITLE_POP))  # the title is restored all the same

    def test_x11_finds_the_window_by_its_title(self):
        """xdotool lists the windows bearing the mark; only one of the terminal's own counts."""
        written = []

        def search(cmd, **_k):
            if cmd[:3] == ["xdotool", "search", "--name"]:
                written.append(self.written())
                return mock.Mock(stdout="999\n" + ("12\n" if cmd[3].encode() in written[-1] else ""))
            raise AssertionError(cmd)
        with mock.patch.object(overseer, "x_windows", lambda pid: ["11", "12"]), \
                mock.patch.object(overseer.subprocess, "run", search):
            self.assertEqual(overseer.probe_x_window(50, self.tty), "12")  # 999 is another app's window
        self.assertTrue(self.written().endswith(overseer.TITLE_POP))
        with mock.patch.object(overseer, "x_windows", lambda pid: []):
            self.assertIsNone(overseer.probe_x_window(50, self.tty))  # no X window: nothing to ask

    def test_one_window_is_probed_for_its_tab(self):
        """One window can hold the session's tab behind another: it is probed all the same."""
        listed = self.windows(0)
        with mock.patch.object(overseer, "select_marked_tab", lambda owner, mark: False):
            self.assertEqual(overseer.probe_window(50, self.tty, windows=lambda o: listed(o)[:1] and
                                                   (1, listed(o)[1][:1])), (0, 1))

    def test_no_window_listed_needs_no_probe(self):
        self.assertIsNone(overseer.probe_window(50, self.tty, windows=lambda o: None))
        self.assertIsNone(overseer.probe_window(50, self.tty, windows=lambda o: (0, [])))
        self.assertEqual(self.written(), b"")  # nothing written to the tab

    def test_a_background_tab_is_brought_forward(self):
        """Its window shows another tab's title until the tab is selected; then the window bears it."""
        selected, titles = [], ["one", "two"]

        def listed(_owner):
            seen = re.findall(rb"\033\]2;([^\007]*)\007", self.written())
            if seen:
                self.mark = seen[-1].decode()
            if selected:
                titles[1] = self.mark
            return 2, list(titles)

        def select(owner, mark):
            selected.append((owner, mark))
            return True
        with mock.patch.object(overseer, "select_marked_tab", select):
            self.assertEqual(overseer.probe_window(50, self.tty, windows=listed), (1, 2))
        self.assertEqual(selected, [(50, self.mark)])  # once

    def test_the_probed_window_wins_over_what_was_learned(self):
        asked = []  # the tmux client 70 shows the session; the GUI learned the first window (0)
        with mock.patch.object(overseer, "terminal_of", lambda pid, o: overseer.Found(70, ordinal=o)), \
                mock.patch.object(overseer, "wayland", lambda: True), \
                mock.patch.object(overseer, "tty_of", lambda pid: "/dev/pts/9"), \
                mock.patch.object(overseer, "window_pid", lambda pid: 50), \
                mock.patch.object(overseer, "probes_titles", lambda owner: True), \
                mock.patch.object(overseer, "probe_window", lambda owner, tty: (2, 3)), \
                mock.patch.object(overseer, "terminal_without_tabs", lambda pid: True), \
                mock.patch.object(overseer, "raise_window",
                                  lambda pid, hint, o: asked.append(o) or overseer.Raise("ok (win 3/3)", o, 3)):
            raised = overseer.focus_session(80, 0)
            self.assertEqual((asked, raised.status), ([2], "ok (win 3/3)"))  # the tab is in front: no "no tab"
            overseer.focus_session(80, 1, probe=False)  # named in the menu: the user's word stands
            self.assertEqual(asked, [2, 1])


    def probed(self, x11=False, vte=True, xid=None):
        """(windows asked of raise_window, owners probed, X ids activated) for one click."""
        asked, probed, activated = [], [], []
        with mock.patch.object(overseer, "terminal_of", lambda pid, o: overseer.Found(70, ordinal=o)), \
                mock.patch.object(overseer, "wayland", lambda: not x11), \
                mock.patch.object(overseer, "tty_of", lambda pid: "/dev/pts/9"), \
                mock.patch.object(overseer, "window_pid", lambda pid: 50), \
                mock.patch.object(overseer, "probes_titles", lambda owner: vte), \
                mock.patch.object(overseer, "probe_window", lambda owner, tty: probed.append(owner) or (2, 3)), \
                mock.patch.object(overseer, "probe_x_window", lambda owner, tty: probed.append(owner) or xid), \
                mock.patch.object(overseer.subprocess, "run", lambda cmd, **k: activated.append(cmd[-1])), \
                mock.patch.object(overseer, "terminal_without_tabs", lambda pid: False), \
                mock.patch.object(overseer, "raise_window",
                                  lambda pid, hint, o: asked.append(o) or overseer.Raise("ok (app window)")):
            self.status = overseer.focus_session(80, 1).status
        return asked, probed, activated

    def test_x11_raises_the_window_bearing_the_mark_by_its_id(self):
        """X11 used to raise the first window of gnome-terminal-server, whichever held the session."""
        self.assertEqual(self.probed(x11=True, xid="4242"), ([], [50], ["4242"]))
        self.assertEqual(self.status, "ok (app window)")

    def test_x11_without_an_answer_raises_as_before(self):
        self.assertEqual(self.probed(x11=True, xid=None), ([1], [50], []))

    def test_a_terminal_without_a_title_stack_is_not_probed(self):
        """It could not restore the title: the mark would stay. The window learned is raised instead."""
        self.assertEqual(self.probed(vte=False), ([1], [], []))
        self.assertEqual(self.probed(x11=True, vte=False, xid="4242"), ([1], [], []))
        self.assertEqual(self.probed(), ([2], [50], []))

    def test_only_vte_terminals_are_probed(self):
        with mock.patch("builtins.open", mock.mock_open(read_data="gnome-terminal-\n")):
            self.assertTrue(overseer.probes_titles(50))
        with mock.patch("builtins.open", mock.mock_open(read_data="wezterm-gui\n")):
            self.assertFalse(overseer.probes_titles(50))
        self.assertFalse(overseer.probes_titles(2 ** 22 + 1))  # gone


class EditorWindows(unittest.TestCase):
    """A session in the terminal of VS Code: every window belongs to one process, and the window title
    names the folder it opened, never the terminal's title."""

    TITLES: ClassVar[list] = ["Welcome - SaintCastBot - Visual Studio Code",
                              "main.py - overseer - Visual Studio Code", "README.md — Hermes — Cursor"]

    def test_the_window_of_the_session_s_folder(self):
        self.assertEqual(overseer.folder_window(self.TITLES, "/mnt/data/Hermes/overseer/tests"), 1)
        self.assertEqual(overseer.folder_window(self.TITLES, "/mnt/data/Hermes/SaintCastBot"), 0)
        self.assertEqual(overseer.folder_window(self.TITLES, "/mnt/data/Hermes/other"), 2)  # a parent folder

    def test_no_window_told_apart_is_no_answer(self):
        self.assertIsNone(overseer.folder_window(self.TITLES, "/elsewhere"))
        twice = ["a - proj - Visual Studio Code", "b - proj - Visual Studio Code"]
        self.assertIsNone(overseer.folder_window(twice, "/w/proj"))  # one folder, two windows
        self.assertIsNone(overseer.folder_window(["Visual Studio Code"], "/w/proj"))

    def chain_env(self, term=b"vscode"):
        return (mock.patch.object(overseer, "environ", lambda pid: {b"TERM_PROGRAM": term}),
                mock.patch.object(overseer.os, "readlink", lambda path: "/w/overseer"))

    def test_wayland_raises_the_folder_s_window_of_the_main_process(self):
        e, r = self.chain_env()
        asked = []
        with e, r, mock.patch.object(overseer, "wayland", lambda: True), \
                mock.patch.object(overseer, "list_windows",
                                  lambda p: (2, ["x - SaintCastBot - Visual Studio Code",
                                                 "y - overseer - Visual Studio Code"]) if p == 3 else (0, [])), \
                mock.patch.object(overseer, "activate_by_pid", lambda p, h, o: asked.append((p, o)) or (True, o, 2)):
            raised = overseer.editor_window(1, [1, 2, 3])  # session, terminal helper, main process
        self.assertEqual((asked, raised.status), ([(3, 1)], "ok (win 2/2)"))

    def test_x11_raises_the_folder_s_window_by_its_id(self):
        e, r = self.chain_env()
        names = {"11": "x - SaintCastBot - Visual Studio Code", "12": "y - overseer - Visual Studio Code"}
        ran = []

        def run(cmd, **_k):
            ran.append(cmd)
            return mock.Mock(stdout=names.get(cmd[-1], ""))
        with e, r, mock.patch.object(overseer, "wayland", lambda: False), \
                mock.patch.object(overseer, "x_windows", lambda p: ["11", "12"] if p == 3 else []), \
                mock.patch.object(overseer.subprocess, "run", run):
            raised = overseer.editor_window(1, [1, 2, 3])
        self.assertEqual(raised.status, "ok (app window)")
        self.assertEqual(ran[-1], ["xdotool", "windowactivate", "12"])

    def test_not_an_editor_is_left_to_the_others(self):
        e, r = self.chain_env(term=b"tmux")
        with e, r:
            self.assertIsNone(overseer.editor_window(1, [1, 2, 3]))

    def test_the_menu_lists_the_windows_of_the_main_process(self):
        """VS Code's terminals run under a helper `code`, which owns no window: the main `code` does."""
        table = {10: (20, 5, 0, "zsh", b""), 20: (30, 0, 0, "code", b""), 30: (40, 0, 0, "code", b""),
                 40: (1, 0, 0, "gnome-shell", b""), 1: (0, 0, 0, "systemd", b"")}
        with mock.patch.object(overseer, "shown_by", lambda pid: pid), \
                mock.patch.object(overseer, "ancestors", lambda pid: [10, 20, 30, 40]):
            self.assertEqual(overseer.tab_of(10, table), (30, 10))


class WindowMemory(unittest.TestCase):
    """The window of a multi-window terminal that holds a session, learned once and kept on disk.

    A GNOME Terminal process owns every one of its windows and nothing outside says which one holds a
    session, so the window the user names has to survive a restart of the board — and a window opened
    or closed renumbers them, which makes what was learned wrong rather than merely stale.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old = overseer.STATE
        self.addCleanup(setattr, overseer, "STATE", self.old)
        overseer.STATE = os.path.join(self.tmp.name, "state.json")
        self.key = ("tab", 4242, 1_000_000.0)

    def alive(self, pid):
        return 1_000_000.0 if pid == 4242 else None

    def test_a_named_window_is_remembered_across_a_restart(self):
        learned = {}
        self.assertTrue(overseer.remember_window(learned, self.key, 2, 4))
        overseer.save_windows(learned)
        with mock.patch.object(overseer, "proc_start_epoch", self.alive):
            self.assertEqual(overseer.load_windows(), {self.key: (2, 4)})

    def test_the_same_window_is_not_rewritten(self):
        learned = {self.key: (2, 4)}
        self.assertFalse(overseer.remember_window(learned, self.key, 2, 4))  # nothing to save

    def test_a_reshaped_terminal_forgets_its_window(self):
        # A window opened or closed: the numbers moved, so the old one would raise a stranger.
        learned = {self.key: (2, 4)}
        self.assertTrue(overseer.remember_window(learned, self.key, 2, 5))
        self.assertEqual(learned, {})

    def test_one_window_is_not_worth_a_reminder(self):
        learned = {self.key: (0, 2)}
        self.assertTrue(overseer.remember_window(learned, self.key, 0, 1))
        self.assertEqual(learned, {})
        self.assertFalse(overseer.remember_window(learned, self.key, 0, 1))

    def test_the_memory_of_a_finished_session_is_dropped(self):
        overseer.save_windows({self.key: (2, 4), ("tab", 9999, 5.0): (1, 3),  # that tab closed
                               ("tab", 4242, 7.0): (1, 3),  # its pid went to another process
                               ("hermes", 4242, 1_000_000.0): (1, 3)})  # learned per session: dropped
        with mock.patch.object(overseer, "proc_start_epoch", self.alive):
            self.assertEqual(overseer.load_windows(), {self.key: (2, 4)})

    def test_an_unreadable_memory_does_not_stop_the_board(self):
        overseer.save_state("windows", {"not": "a list of entries"})
        self.assertEqual(overseer.load_windows(), {})
        with open(overseer.STATE, "w") as f:
            f.write("[[" + "1, 2]")  # a truncated write must not raise either
        self.assertEqual(overseer.load_windows(), {})

    def test_a_missing_file_is_an_empty_memory(self):
        self.assertEqual(overseer.load_windows(), {})


class State(unittest.TestCase):
    """One state.json next to the config holds every choice made by clicking."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"OVERSEER_CONFIG": os.path.join(self.tmp.name, "x.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(setattr, overseer, "STATE", overseer.STATE)
        overseer.STATE = os.path.join(self.tmp.name, "state.json")

    def test_a_saved_key_is_read_back_and_others_are_kept(self):
        overseer.save_state("theme", "crt")
        self.assertEqual(overseer.load_state()["theme"], "crt")
        overseer.save_state("hidden", [["claude", 1, 2.0]])
        self.assertEqual(overseer.load_state(), {"theme": "crt", "hidden": [["claude", 1, 2.0]]})

    def test_a_broken_file_is_empty(self):
        with open(overseer.STATE, "w") as f:
            f.write("{broken")
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(overseer.load_state(), {})

    def test_old_cache_files_move_into_state(self):
        cache = os.path.join(self.tmp.name, "cache")
        os.makedirs(os.path.join(cache, "art"))
        with open(os.path.join(cache, "theme"), "w") as f:
            f.write("crt\n")
        with open(os.path.join(cache, "hidden.json"), "w") as f:
            json.dump([["claude", 1, 2.0]], f)
        with open(os.path.join(cache, "windows.json"), "w") as f:
            json.dump([[["hermes", 3, 4.0], 1, 2]], f)
        overseer.migrate_state(cache, overseer.STATE)
        self.assertEqual(overseer.load_state(), {"theme": "crt", "hidden": [["claude", 1, 2.0]],
                                                 "windows": [[["hermes", 3, 4.0], 1, 2]]})
        self.assertEqual(os.listdir(cache), ["art"])

    def test_no_migration_when_the_config_is_overridden(self):
        with mock.patch.object(overseer, "migrate_state") as migrate, \
                mock.patch.object(overseer, "ensure_config"), \
                mock.patch.object(overseer, "run_gui"), \
                mock.patch.object(sys, "argv", ["overseer.py"]):
            overseer.main()
        migrate.assert_not_called()


class Config(unittest.TestCase):
    def test_merge_keeps_defaults_and_drops_unknown(self):
        c = overseer.merge_config({"fields": {"model": False, "bogus": 1}, "hide": {"after": 120}, "x": {}})
        self.assertFalse(c["fields"]["model"])
        self.assertTrue(c["fields"]["folder"])
        self.assertNotIn("bogus", c["fields"])
        self.assertEqual(c["hide"]["after"], 7200)  # minutes -> s
        self.assertTrue(overseer.DEFAULT_CONFIG["fields"]["model"])  # defaults untouched

    def test_minimal_section_keeps_other_defaults(self):
        m = overseer.merge_config({"minimal": {"model": True}})["minimal"]
        self.assertEqual(m, {"timer": True, "logo": True, "name": True, "provider": False, "model": True,
                             "sign": True})
        self.assertIn("[minimal]", overseer.CONFIG_TEMPLATE)

    def test_bad_steps_fall_back(self):
        c = overseer.merge_config({"colors": {"steps": "red"}})
        self.assertEqual(c["colors"]["steps"], overseer.DEFAULT_CONFIG["colors"]["steps"])
        self.assertEqual(overseer.thresholds(c), (300, 3600))

    def test_broken_toml_recorded_then_cleared(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.toml")
            with open(path, "w") as f:
                f.write("[colors\nsteps = ")
            saved = dict(overseer._CFG)
            try:
                with mock.patch.object(overseer, "CONFIG", path), mock.patch("sys.stderr", io.StringIO()) as err:
                    overseer._CFG["mtime"] = None
                    self.assertIs(overseer.config(), overseer.DEFAULT_CONFIG)
                    self.assertEqual(len(overseer._CFG["errors"]), 1)
                    self.assertIn("ignored", err.getvalue())
                    with open(path, "w") as f:
                        f.write("[hide]\nafter = 1\n")
                    os.utime(path, (1, 12345))
                    self.assertEqual(overseer.config()["hide"]["after"], 60)
                    self.assertEqual(overseer._CFG["errors"], [])
            finally:
                overseer._CFG.update(saved)

    def test_bad_colours_keep_default_steps_with_one_message(self):
        default = overseer.DEFAULT_CONFIG["colors"]["steps"]
        saved = overseer._CFG["errors"]
        try:
            for bad in ([[0, "green"], [5, "yellow"]], [[0, "#12"]], [["5", "#112233"]]):
                overseer._CFG["errors"] = []
                c = overseer.merge_config({"colors": {"steps": bad}})
                self.assertEqual(c["colors"]["steps"], default)
                self.assertEqual(len(overseer._CFG["errors"]), 1)
            overseer._CFG["errors"] = []
            c = overseer.merge_config({"colors": {"steps": [[1, "#abc"], [0, "#112233"]], "busy": "blue"}})
            self.assertEqual(c["colors"]["steps"], [[0, "#112233"], [60, "#aabbcc"]])
            self.assertEqual(len(overseer._CFG["errors"]), 1)  # busy only
        finally:
            overseer._CFG["errors"] = saved

    def test_age_colour_fades(self):
        steps = [[0, "#000000"], [100, "#ffffff"]]
        self.assertEqual(overseer.age_colour(0, steps), "#000000")
        self.assertEqual(overseer.age_colour(50, steps), "#808080")
        self.assertEqual(overseer.age_colour(999, steps), "#ffffff")

    def test_hide_dead(self):
        now = time.time()
        rows = [row(since=now - 10), row(since=now - 9999), row(since=now - 9999, waiting="ok?")]
        self.assertEqual(len(overseer.hide_dead(rows, 3600)), 2)
        self.assertEqual(len(overseer.hide_dead(rows, 0)), 3)

    def test_show_idle_brings_back_idle_hidden(self):
        """The "N hidden" count includes idle-hidden rows: "Show hidden sessions" must bring them back."""
        now = time.time()
        rows = [row(since=now - 10), row(since=now - 9999)]
        for name, value in (("all_rows", lambda: rows), ("load_hidden", list)):
            self.addCleanup(setattr, overseer, name, getattr(overseer, name))
            setattr(overseer, name, value)
        cfg = {"hide": {"after": 3600}}
        self.assertEqual(len(overseer.visible_rows(cfg)[0]), 1)
        self.assertEqual(overseer.visible_rows(cfg, show_idle=True), (rows, 2))

    def test_live_reload(self):
        self.addCleanup(setattr, overseer, "CONFIG", overseer.CONFIG)
        with tempfile.TemporaryDirectory() as d:
            overseer.CONFIG = os.path.join(d, "c.toml")
            overseer._CFG["mtime"] = "unset"
            self.assertEqual(overseer.config(), overseer.DEFAULT_CONFIG)
            with open(overseer.CONFIG, "w") as f:
                f.write("[hide]\nafter = 1\n[colors]\nsteps = [[0, \"#000\"], [5, \"#fff\"]]\n")
            self.assertEqual(overseer.config()["hide"]["after"], 60)
            self.assertEqual(overseer.config()["colors"]["steps"][1][0], 300)


class Provider(unittest.TestCase):
    """The provider that bills each row: from Hermes and OpenCode databases, and empty for Claude Code."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = time.time()

    def test_hermes_row_has_the_billing_provider(self):
        db = os.path.join(self.tmp.name, "state.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL, cwd TEXT, title TEXT, "
                    "model TEXT, model_config TEXT, billing_provider TEXT)")
        con.execute("CREATE TABLE messages (session_id TEXT, timestamp REAL, role TEXT, tool_calls TEXT)")
        con.execute("INSERT INTO sessions VALUES ('s1', 'cli', ?, '/w', 'chat', 'deepseek-v4', NULL, 'openrouter')",
                    (self.t,))
        con.execute("INSERT INTO messages VALUES ('s1', ?, 'user', NULL)", (self.t + 5,))
        con.commit()
        con.close()
        with mock.patch.object(overseer, "hermes_pids", return_value=[42]), \
                mock.patch.object(overseer, "hermes_db", return_value=db), \
                mock.patch.object(overseer, "proc_start_epoch", return_value=self.t), \
                mock.patch.object(overseer, "hermes_assign", return_value={42: "s1"}):
            rows = overseer.hermes_rows()
        self.assertEqual([(r.kind, r.model, r.provider) for r in rows], [("hermes", "deepseek-v4", "openrouter")])

    def test_opencode_row_has_the_provider_of_the_last_reply(self):
        odir = os.path.join(self.tmp.name, "opencode")
        os.makedirs(odir)
        con = sqlite3.connect(os.path.join(odir, "opencode.db"))
        con.execute("CREATE TABLE session_v2 (id TEXT, title TEXT, model TEXT, time_created INTEGER, directory TEXT, "
                    "parent_id TEXT, time_archived INTEGER)")
        con.execute("CREATE TABLE session_message (session_id TEXT, seq INTEGER, type TEXT, data TEXT, "
                    "time_created INTEGER)")
        ms = int(self.t * 1000)
        con.execute("INSERT INTO session_v2 VALUES ('s1', 'chat', ?, ?, '/w', NULL, NULL)",
                    ('{"id":"deepseek-flash","providerID":"deepseek"}', ms))
        con.execute("INSERT INTO session_message VALUES ('s1', 1, 'user', '{}', ?)", (ms + 1000,))
        con.execute("INSERT INTO session_message VALUES ('s1', 2, 'assistant', ?, ?)",
                    (json.dumps({"model": {"id": "deepseek-flash", "providerID": "openrouter"}, "content": []}),
                     ms + 2000))
        con.commit()
        con.close()
        with mock.patch.object(overseer, "OPENCODE_DIR", odir), \
                mock.patch.object(overseer, "opencode_tuis", return_value=[(42, None)]), \
                mock.patch.object(overseer, "proc_start_epoch", return_value=self.t), \
                mock.patch.object(overseer.os, "readlink", return_value="/w"):
            rows = overseer.opencode_rows()
        self.assertEqual([(r.kind, r.model, r.provider) for r in rows],
                         [("opencode", "deepseek-flash", "openrouter")])

    def test_short_provider_in_the_pill(self):
        def row(p, m="opus-5-5"):
            return overseer.Row("hermes", "n", "/", 1, False, 0, model=m, provider=p)
        self.assertEqual([overseer.fmt_provider(row(p)) for p in
                          ("anthropic", "openai", "openrouter", "deepseek", "google", "mistralai", "")],
                         ["anth", "oai", "or", "deep", "goog", "mist", ""])
        self.assertEqual(overseer.fmt_model(row("anthropic")), "anth opus-5-5")
        self.assertEqual(overseer.fmt_model(row("")), "opus-5-5")
        self.assertEqual(overseer.fmt_model(row("openrouter", "")), "")
        off = dict(overseer.DEFAULT_CONFIG["fields"], provider=False)
        self.assertEqual(overseer.fmt_model(row("anthropic"), off), "opus-5-5")

    def test_claude_row_is_anthropic(self):
        cdir = os.path.join(self.tmp.name, "claude")
        os.makedirs(f"{cdir}/sessions")
        p = subprocess.Popen(["sleep", "60"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        with open(f"{cdir}/sessions/{p.pid}.json", "w") as f:
            json.dump({"pid": p.pid, "procStart": str(overseer.proc_stat(p.pid)[2]), "sessionId": "abcd1234",
                       "cwd": "/proj", "startedAt": self.t * 1000, "kind": "interactive", "status": "idle"}, f)
        with mock.patch.object(overseer, "CLAUDE_DIR", cdir):
            rows = overseer.claude_rows()
        self.assertEqual([r.provider for r in rows], ["anthropic"])


class UninstallTargets(unittest.TestCase):
    def test_lists_and_skips(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(overseer.uninstall_targets(home), [])
            cfg = Path(home, ".config/overseer"); cfg.mkdir(parents=True)
            cache = Path(home, ".cache/overseer"); cache.mkdir(parents=True)
            ext = Path(home, ".local/share/gnome-shell/extensions/overseer-focus@theo"); ext.mkdir(parents=True)
            auto = Path(home, ".config/autostart"); auto.mkdir(parents=True)
            desk = auto / "overseer.desktop"
            desk.write_text("[Desktop Entry]\nExec=python3 /x/other.py\n")
            paths = [p for p, _ in overseer.uninstall_targets(home)]
            self.assertEqual(paths, [str(cfg), str(cache), str(ext)])
            desk.write_text("[Desktop Entry]\nExec=python3 /x/overseer.py\n")
            paths = [p for p, _ in overseer.uninstall_targets(home)]
            self.assertEqual(paths, [str(cfg), str(cache), str(desk), str(ext)])

    def test_lists_both_extension_names(self):
        with tempfile.TemporaryDirectory() as home:
            new = Path(home, ".local/share/gnome-shell/extensions/overseer-focus@aiverflow.github.io")
            old = Path(home, ".local/share/gnome-shell/extensions/overseer-focus@theo")
            new.mkdir(parents=True); old.mkdir(parents=True)
            paths = [p for p, _ in overseer.uninstall_targets(home)]
            self.assertEqual(sorted(paths), sorted([str(new), str(old)]))


class DesktopMemory(unittest.TestCase):
    def test_desktop_app_memory_says_app(self):
        with mock.patch.object(overseer, "rss_mb", return_value=128):
            desk = overseer.Row("hermes-desktop", "x", "/", 1, False, 0)
            cli = overseer.Row("hermes", "x", "/", 1, False, 0)
            self.assertEqual(overseer.fmt_meta(desk), "128 MB app")
            self.assertEqual(overseer.fmt_meta(cli), "128 MB")


class PromptCache(unittest.TestCase):
    def hermes_db(self, clock):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "state.db")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE sessions (id TEXT, prompt_cache_clock TEXT)")
        con.execute("CREATE TABLE messages (session_id TEXT, active INT, compacted INT)")
        con.execute("INSERT INTO sessions VALUES ('s', ?)", (json.dumps(clock) if clock else None,))
        con.commit()
        return con

    def test_hermes_clock(self):
        con = self.hermes_db({"estimated_until": 1796609982.5, "sent_at": 1796608182.0, "generation": 0})
        self.assertEqual(overseer.hermes_cache(con, "s"), (1796609982.5, 1796608182.0))

    def test_hermes_null_clock(self):
        self.assertIsNone(overseer.hermes_cache(self.hermes_db(None), "s"))

    def test_hermes_compacted_is_cold(self):
        con = self.hermes_db({"estimated_until": 2000.0, "sent_at": 1000.0, "generation": 0})
        con.execute("INSERT INTO messages VALUES ('s', 0, 1)")
        self.assertEqual(overseer.hermes_cache(con, "s"), (1000.0, 1000.0))

    def test_hermes_no_column(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE sessions (id TEXT)")
        self.assertIsNone(overseer.hermes_cache(con, "s"))

    @staticmethod
    def line(ts, m5=0, h1=0):
        return json.dumps({"type": "assistant", "timestamp": ts, "message": {"model": "claude-opus-5-5", "usage": {
            "cache_creation": {"ephemeral_5m_input_tokens": m5, "ephemeral_1h_input_tokens": h1}}}})

    T1, T2 = "2026-12-07T10:00:00.000Z", "2026-12-07T10:05:00.000Z"
    E1 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc).timestamp()

    def test_claude_1h(self):
        self.assertEqual(overseer.claude_cache(self.line(self.T1, h1=1372)), (self.E1 + 3600, self.E1))

    def test_claude_5m(self):
        self.assertEqual(overseer.claude_cache(self.line(self.T1, m5=50)), (self.E1 + 300, self.E1))

    def test_claude_read_only_uses_earlier_tier(self):
        tail = "\n".join([self.line(self.T1, h1=10), self.line(self.T2)])
        self.assertEqual(overseer.claude_cache(tail), (self.E1 + 300 + 3600, self.E1 + 300))

    def test_claude_no_split(self):
        self.assertIsNone(overseer.claude_cache(self.line(self.T1)))

    def row(self, model, provider):
        r = overseer.Row("hermes", "n", "", 1, False, 1000.0, model=model, provider=provider)
        r.cache_until, r.cache_at, r.cache_source = 5000.0, 900.0, "hermes"
        return r

    def test_rule_model_only(self):
        rules = overseer.cache_rules([{"model": "deepseek", "ttl": 240}])
        r = self.row("deepseek-flash", "deepseek")
        overseer.apply_cache_rules([r], rules)
        self.assertEqual((r.cache_until, r.cache_source), (900.0 + 240 * 60, "rule"))

    def test_rule_model_and_provider(self):
        rules = overseer.cache_rules([{"model": "deepseek", "provider": "^openrouter$", "ttl": 10},
                                      {"model": "deepseek", "provider": "^deepseek$", "ttl": 20}])
        r = self.row("deepseek-flash", "deepseek")
        overseer.apply_cache_rules([r], rules)
        self.assertEqual(r.cache_until, 900.0 + 20 * 60)

    def test_no_match_keeps_tool_value(self):
        r = self.row("opus-5-5", "anthropic")
        overseer.apply_cache_rules([r], overseer.cache_rules([{"model": "deepseek", "ttl": 20}]))
        self.assertEqual((r.cache_until, r.cache_source), (5000.0, "hermes"))

    def test_bad_rules_ignored(self):
        saved = overseer._CFG["errors"]
        overseer._CFG["errors"] = []
        try:
            rules = overseer.cache_rules([{"model": "(", "ttl": 5}, {"model": "x"}, {"model": "ok", "ttl": 5}])
            self.assertEqual(len(rules), 1)
            self.assertEqual(len(overseer._CFG["errors"]), 2)  # one config error per broken rule
        finally:
            overseer._CFG["errors"] = saved

    def test_merge_config_and_list_text(self):
        self.assertEqual(len(overseer.merge_config({"cache": {"rules": [{"model": "a", "ttl": 1}]}})["cache"]["rules"]), 1)
        self.assertEqual(overseer.merge_config({})["cache"]["rules"], [])
        r = self.row("m", "p")
        self.assertEqual(overseer.fmt_cache(r, now=5000.0 - 720), "  cache 12m")
        self.assertEqual(overseer.fmt_cache(r, now=6000.0), "  cache cold")
        r.cache_until = None
        self.assertEqual(overseer.fmt_cache(r), "")



class TimerView(unittest.TestCase):
    NOW = 1_000_000.0
    CFG = overseer.DEFAULT_CONFIG

    def r(self, left=None, age=600, ttl=3600, **kw):
        x = row(since=self.NOW - age, **kw)
        if left is not None:
            x.cache_until = self.NOW + left
            x.cache_at = x.cache_until - ttl
        return x

    def view(self, x, mode):
        return overseer.timer_view(x, mode, self.NOW, self.CFG)

    def test_countdown(self):
        self.assertEqual(self.view(self.r(12 * 60), "countdown")[0], "● 12m")
        text, colour, _, _ = self.view(self.r(30), "countdown")
        red, green, _ = overseer._rgb(colour)
        self.assertEqual(text, "● <1m")
        self.assertTrue(red > 200 and green < 100, colour)  # red (30 s into the fade to yellow)
        text, colour, _, _ = self.view(self.r(-180), "countdown")
        self.assertEqual((text, colour), ("○ -3m", self.CFG["colors"]["steps"][-1][1]))
        self.assertEqual(self.view(self.r(-7200), "countdown")[0], "○ -2h")
        text, _, fill, italic = self.view(self.r(), "countdown")
        self.assertEqual((text, fill, italic), ("10m", None, True))

    def test_age(self):
        self.assertEqual(self.view(self.r(-60), "age")[0], "○ " + overseer.fmt_age(600))
        self.assertEqual(self.view(self.r(60), "age")[:2],
                         ("10m", overseer.age_colour(600, self.CFG["colors"]["steps"])))

    def test_underline(self):
        self.assertAlmostEqual(self.view(self.r(1800), "underline")[2], 0.5)
        self.assertEqual(self.view(self.r(-10), "underline")[2], 0)
        self.assertIsNone(self.view(self.r(), "underline")[2])

    def test_waiting_and_busy(self):
        for mode in overseer.TIMER_MODES:
            self.assertEqual(self.view(self.r(60, waiting="input"), mode)[1], "#a855f7")
            self.assertEqual(self.view(self.r(60, busy=True), mode)[:2], ("busy", "#3b82f6"))


class ScaleCss(unittest.TestCase):
    def test_session_name_has_one_size_in_every_theme(self):
        import themes
        for label, css in [("base", themes.CSS.decode())] + list(themes.THEMES.items()):
            for m in re.finditer(r"\.name\s*\{[^}]*?font-size:\s*(\d+)px", css):
                self.assertEqual(m.group(1), "11", label)

    def test_window_has_no_band_around_it(self):
        import themes
        css = themes.CSS.decode()
        m = re.search(r"window\.solid-csd decoration \{([^}]*)\}", css)
        self.assertIn("padding: 0", m.group(1))  # the system theme's solid decoration pads 4px and paints it
        self.assertIn("background: none", m.group(1))

    def test_light_themes_have_a_one_pixel_border(self):
        import themes
        for name in ("light", "terminal-light"):
            self.assertRegex(themes.THEMES[name], r"window\.solid-csd decoration \{ border: 1px solid #")

    def test_scales_every_font_size(self):
        css = ".a { font-size: 12px; } .b { font-size:10px; padding: 4px; }"
        self.assertEqual(overseer.scale_css(css, 1.5), ".a { font-size: 18px; } .b { font-size: 15px; padding: 4px; }")

    def test_bytes_and_identity(self):
        self.assertEqual(overseer.scale_css(b"x { font-size: 8px; }", 1.0), b"x { font-size: 8px; }")
        self.assertEqual(overseer.scale_css(b"x { font-size: 8px; }", 0.7), b"x { font-size: 6px; }")

    def test_clamp_zoom(self):
        self.assertEqual(overseer.clamp_zoom(5), 2.0)
        self.assertEqual(overseer.clamp_zoom(0.1), 0.7)
        self.assertEqual(overseer.clamp_zoom(1.1000001), 1.1)
        self.assertEqual(overseer.clamp_zoom("junk"), 1.0)


class Antigravity(unittest.TestCase):
    """agy CLI and Antigravity desktop rows, read from fake conversation_summaries databases."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = overseer.ANTIGRAVITY
        overseer.ANTIGRAVITY = self.tmp.name
        self.addCleanup(setattr, overseer, "ANTIGRAVITY", old)
        self.cli_db = os.path.join(self.tmp.name, "antigravity-cli", "conversation_summaries.db")
        self.gui_db = os.path.join(self.tmp.name, "antigravity", "conversation_summaries.db")
        self.t = time.time()

    @staticmethod
    def stamp(epoch):
        """The summaries' timestamp format: ISO with nanoseconds and an offset."""
        return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f") + "123+00:00"

    def db(self, path, rows):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, "
                    "workspace_uris TEXT, status TEXT, not_fully_idle INTEGER, step_count INTEGER, "
                    "last_modified_time TEXT, app_data_dir TEXT)")
        for r in rows:
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
        con.commit()
        con.close()

    def conversation(self, cid, title="chat", preview="", folder="/w", folder_uris=None, status="CASCADE_RUN_STATUS_IDLE",
                     not_idle=0, steps=2, modified=None, app="antigravity-cli"):
        uris = folder_uris if folder_uris is not None else json.dumps([f"file://{folder}"])
        return (cid, title, preview, uris, status, not_idle, steps, self.stamp(self.t if modified is None else modified), app)

    def test_agy_when_reads_nanoseconds(self):
        self.assertEqual(overseer.agy_when("2026-12-17 23:28:49.462160832+00:00"),
                         datetime(2026, 12, 17, 23, 28, 49, 462160, tzinfo=timezone.utc).timestamp())
        self.assertIsNone(overseer.agy_when("not a date"))
        self.assertIsNone(overseer.agy_when(None))

    def test_cli_row_follows_the_presence_lock(self):
        self.db(self.cli_db, [self.conversation("c1", title="Fix the bug", folder="/home/theo/proj"),
                              self.conversation("c2", title="Other")])
        procs = {42: (1, 34816, 0, b"agy", b"/home/theo/.local/bin/agy\0")}
        with mock.patch.object(overseer, "procs", return_value=procs), \
                mock.patch.object(overseer, "same_ns", return_value=True), \
                mock.patch.object(overseer, "agy_locks", return_value=["c1"]):
            rows = overseer.agy_rows()
        self.assertEqual([(r.kind, r.name, r.cwd, r.pid, r.busy) for r in rows],
                         [("antigravity", "Fix the bug", "/home/theo/proj", 42, False)])
        self.assertAlmostEqual(rows[0].since, self.t, delta=1)

    def test_cli_busy_while_running_or_not_fully_idle(self):
        self.db(self.cli_db, [self.conversation("c1", status="CASCADE_RUN_STATUS_RUNNING"),
                              self.conversation("c2", status="CASCADE_RUN_STATUS_IDLE", not_idle=1),
                              self.conversation("c3", status="CASCADE_RUN_STATUS_IDLE")])
        procs = {42: (1, 34816, 0, b"agy", b"agy\0")}
        for cid, busy in (("c1", True), ("c2", True), ("c3", False)):
            with mock.patch.object(overseer, "procs", return_value=procs), \
                    mock.patch.object(overseer, "same_ns", return_value=True), \
                    mock.patch.object(overseer, "agy_locks", return_value=[cid]):
                self.assertEqual([r.busy for r in overseer.agy_rows()], [busy], cid)

    def test_cli_ignores_a_process_without_a_lock(self):
        self.db(self.cli_db, [self.conversation("c1")])
        procs = {42: (1, 34816, 0, b"agy", b"agy\0"), 43: (1, 34816, 0, b"agy", b"agy\0 agentview\0")}
        with mock.patch.object(overseer, "procs", return_value=procs), \
                mock.patch.object(overseer, "same_ns", return_value=True), \
                mock.patch.object(overseer, "agy_locks", side_effect=lambda pid: [] if pid == 43 else ["c1"]):
            self.assertEqual([r.pid for r in overseer.agy_rows()], [42])

    def test_cli_title_falls_back_to_preview_then_new_chat(self):
        self.db(self.cli_db, [self.conversation("c1", title="", preview="Read my html file", folder_uris=""),
                              self.conversation("c2", title="", preview="")])
        procs = {42: (1, 34816, 0, b"agy", b"agy\0")}
        for cid, name, cwd in (("c1", "Read my html file", ""), ("c2", "new chat", "/w")):
            with mock.patch.object(overseer, "procs", return_value=procs), \
                    mock.patch.object(overseer, "same_ns", return_value=True), \
                    mock.patch.object(overseer, "agy_locks", return_value=[cid]):
                rows = overseer.agy_rows()
            self.assertEqual([(r.name, r.cwd) for r in rows], [(name, cwd)], cid)

    def test_locks_are_the_cli_presence_files(self):
        with mock.patch.object(overseer.os, "listdir", return_value=["0", "3", "4"]), \
                mock.patch.object(overseer.os, "readlink", side_effect=[
                    "/dev/pts/11", "/home/theo/.gemini/antigravity-cli/presence/c1.lock",
                    "/home/theo/.gemini/antigravity-cli/log/cli.log"]):
            self.assertEqual(overseer.agy_locks(42), ["c1"])

    def test_desktop_rows_keep_gui_conversations_touched_since_the_app_started(self):
        self.db(self.gui_db, [
            self.conversation("fresh", title="Pricing table", folder="/home/theo/pricing", status="CASCADE_RUN_STATUS_RUNNING",
                              app="antigravity", modified=self.t),
            self.conversation("old", title="Old chat", app="antigravity", modified=self.t - 600),
            self.conversation("mirror", title="CLI chat", app="antigravity-cli", modified=self.t),
        ])
        with mock.patch.object(overseer, "electron_app", return_value=77), \
                mock.patch.object(overseer, "proc_start_epoch", return_value=self.t - 30):
            rows = overseer.agy_desktop_rows()
        self.assertEqual([(r.kind, r.name, r.cwd, r.pid, r.busy) for r in rows],
                         [("antigravity-desktop", "Pricing table", "/home/theo/pricing", 77, True)])

    def test_desktop_rows_need_the_app(self):
        self.db(self.gui_db, [self.conversation("fresh", app="antigravity", modified=self.t)])
        with mock.patch.object(overseer, "electron_app", return_value=None):
            self.assertEqual(overseer.agy_desktop_rows(), [])

    def test_workspace_folder_is_decoded(self):
        self.assertEqual(overseer.agy_workspace('["file:///home/theo/My%20Proj"]'), "/home/theo/My Proj")
        self.assertEqual(overseer.agy_workspace(""), "")
        self.assertEqual(overseer.agy_workspace("junk"), "")

    @staticmethod
    def varint(n):
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)

    def pb(self, field, payload):
        if isinstance(payload, int):
            return self.varint(field << 3) + self.varint(payload)
        return self.varint((field << 3) | 2) + self.varint(len(payload)) + payload

    def conv_db(self, folder, cid, model=b"gemini-4-hydrogen", ctx=15414, window=512000, start=None, prompts=2):
        """A conversation db: gen_metadata {1: {19: model, 9: {10: {1: ctx, 4: window}}}} and steps whose
        step 0 carries the start Timestamp (1: {1: sec, 2: nanos}); every prompt is a step_type 14 row."""
        path = os.path.join(self.tmp.name, folder, "conversations", f"{cid}.db")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        start = self.t - 60 if start is None else start
        sec = int(start)
        nanos = int((start - sec) * 1e9)
        stamp = self.pb(1, self.pb(1, sec) + self.pb(2, nanos))
        gen = self.pb(1, self.pb(19, model) + self.pb(9, self.pb(10, self.pb(1, ctx) + self.pb(4, window))))
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB)")
        con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
        for i in range(prompts):
            con.execute("INSERT INTO steps VALUES (?, 14, ?)", (i * 2, stamp if i == 0 else self.pb(1, self.pb(1, sec + i))))
            con.execute("INSERT INTO steps VALUES (?, 15, ?)", (i * 2 + 1, stamp))
        con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (gen,))
        con.commit()
        con.close()
        return path

    def test_details_come_from_the_conversation_db(self):
        self.db(self.cli_db, [self.conversation("c1", title="Fix the bug", folder="/home/theo/proj")])
        self.conv_db("antigravity-cli", "c1", start=self.t - 90, prompts=3)
        procs = {42: (1, 34816, 0, b"agy", b"agy\0")}
        with mock.patch.object(overseer, "procs", return_value=procs), \
                mock.patch.object(overseer, "same_ns", return_value=True), \
                mock.patch.object(overseer, "agy_locks", return_value=["c1"]):
            rows = overseer.agy_rows()
        r = rows[0]
        self.assertEqual((r.model, r.ctx, r.window, r.turns, r.provider),
                         ("gemini-4-hydrogen", 15414, 512000, 3, "google"))
        self.assertAlmostEqual(r.started, self.t - 90, delta=0.01)

    def test_details_survive_a_missing_conversation_db(self):
        self.db(self.cli_db, [self.conversation("c1", title="Fix the bug")])
        procs = {42: (1, 34816, 0, b"agy", b"agy\0")}
        with mock.patch.object(overseer, "procs", return_value=procs), \
                mock.patch.object(overseer, "same_ns", return_value=True), \
                mock.patch.object(overseer, "agy_locks", return_value=["c1"]):
            rows = overseer.agy_rows()
        self.assertEqual((rows[0].model, rows[0].ctx, rows[0].window, rows[0].turns, rows[0].started),
                         ("", None, None, None, None))

    def test_desktop_row_carries_the_details(self):
        self.db(self.gui_db, [self.conversation("g1", title="Pricing", app="antigravity", modified=self.t)])
        self.conv_db("antigravity", "g1", model=b"gemini-3.7-flash", ctx=26957, window=256000, prompts=4)
        with mock.patch.object(overseer, "electron_app", return_value=77), \
                mock.patch.object(overseer, "proc_start_epoch", return_value=self.t - 30):
            rows = overseer.agy_desktop_rows()
        r = rows[0]
        self.assertEqual((r.model, r.ctx, r.window, r.turns, r.provider),
                         ("gemini-3.7-flash", 26957, 256000, 4, "google"))

    def test_a_non_gemini_model_has_no_provider(self):
        self.assertEqual(overseer.agy_usage(self.pb(1, self.pb(19, b"claude-opus-5") + self.pb(9, self.pb(10, self.pb(1, 5) + self.pb(4, 100))))),
                         ("claude-opus-5", 5, 100))
        self.assertEqual(overseer.agy_usage(b"\xff\xff\xff"), ("", None, None))


class Version(unittest.TestCase):
    def test_version_flag_prints_the_version_and_exits(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["overseer.py", "--version"]), \
                mock.patch("sys.stdout", out), self.assertRaises(SystemExit) as done:
            overseer.main()
        self.assertEqual(done.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"overseer {overseer.__version__}")
        self.assertRegex(overseer.__version__, r"^\d+\.\d+\.\d+$")


class Icon(unittest.TestCase):
    def test_the_icon_ships_next_to_the_script_as_a_square_svg(self):
        import xml.etree.ElementTree as ET
        self.assertEqual(os.path.dirname(overseer.ICON), os.path.dirname(os.path.abspath(overseer.__file__)))
        root = ET.parse(overseer.ICON).getroot()
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual(root.get("viewBox"), "0 0 64 64")

    def test_gtk_can_load_it_at_taskbar_size(self):
        try:
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
        except (ImportError, ValueError):
            self.skipTest("no gi / GdkPixbuf in this python")
        pix = GdkPixbuf.Pixbuf.new_from_file_at_size(overseer.ICON, 16, 16)
        self.assertEqual((pix.get_width(), pix.get_height()), (16, 16))


if __name__ == "__main__":
    unittest.main()
