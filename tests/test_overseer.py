"""Unit tests for overseer.py: pure helpers, with fixtures built in temp folders (no /proc, no real home)."""
import io
import json
import os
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
        app = subprocess.Popen(["sleep", "60", "--flag"])
        try:
            with mock.patch.object(overseer.subprocess, "run") as run:
                self.assertEqual(overseer.open_url("hermes://open/s1", app.pid), "ok (opened in app)")
            self.assertEqual(run.call_args[0][0],
                             [os.readlink(f"/proc/{app.pid}/exe"), "60", "--flag", "hermes://open/s1"])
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

    def test_the_oldest_session_of_a_terminal_is_in_the_first_window(self):
        old, new = self.row(10, 1000.0), self.row(11, 2000.0)  # two sessions, one terminal process
        with mock.patch.object(overseer, "window_pid", lambda pid, table=None: 99):
            self.assertEqual(overseer.window_guess([new, old], old), 0)  # creation order, not row order
            self.assertEqual(overseer.window_guess([new, old], new), 1)

    def test_a_session_in_another_terminal_is_not_counted(self):
        mine, other = self.row(10, 1000.0), self.row(12, 500.0)
        with mock.patch.object(overseer, "window_pid", lambda pid, table=None: 99 if pid == 10 else 98):
            self.assertEqual(overseer.window_guess([other, mine], mine), 0)

    def test_the_terminal_process_is_the_first_ancestor_with_another_tty(self):
        table = {100: (1, 5, 0, b"hermes", b""),  # the session, on /dev/pts/5
                 101: (100, 5, 0, b"bash", b""),  # its shell, same terminal
                 102: (101, 0, 0, b"gnome-terminal-server", b""),  # the terminal itself: no tty
                 1: (0, 0, 0, b"systemd", b"")}
        with mock.patch.object(overseer, "procs", lambda: table), \
                mock.patch.object(overseer, "ancestors", lambda pid: [100, 101, 102, 1]):
            self.assertEqual(overseer.window_pid(100), 102)

    def test_one_process_table_serves_the_whole_board(self):
        # window_pid() scans /proc when it has no table to read: a click on ten sessions used to scan it
        # eleven times. The click reads one table and hands it to every call.
        rows = [self.row(pid, 1000.0 * pid) for pid in (10, 11, 12, 13)]
        seen = []

        def table():
            seen.append(1)
            return {}

        with mock.patch.object(overseer, "proc_table", table), \
                mock.patch.object(overseer, "procs", lambda: seen.append("procs") or {}):
            overseer.window_guess(rows, rows[0], overseer.proc_table())
        self.assertEqual(len(seen), 1)  # one scan, handed to every window_pid() call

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

        def focus_session(pid, window_ordinal=-1):
            seen.append((pid, window_ordinal))
            return overseer.Raise("ok")

        r = self.row(10, 1000.0)
        r.focus_pid = 12  # a background session: its terminal is another process
        with mock.patch.object(overseer, "focus_session", focus_session):
            self.assertEqual(overseer.focus_row(r, 1).status, "ok")
        self.assertEqual(seen, [(12, 1)])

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
        self.key = ("hermes", 4242, 1_000_000.0)

    def alive(self, pid):
        return (0, 0, 0, b"hermes", b"") if pid == 4242 else None

    def test_a_named_window_is_remembered_across_a_restart(self):
        learned = {}
        self.assertTrue(overseer.remember_window(learned, self.key, 2, 4))
        overseer.save_windows(learned)
        with mock.patch.object(overseer, "proc_stat", self.alive):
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
        overseer.save_windows({self.key: (2, 4), ("hermes", 9999, 5.0): (1, 3)})
        with mock.patch.object(overseer, "proc_stat", self.alive):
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
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            rules = overseer.cache_rules([{"model": "(", "ttl": 5}, {"model": "x"}, {"model": "ok", "ttl": 5}])
        self.assertEqual(len(rules), 1)
        self.assertEqual(err.getvalue().count("\n"), 2)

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

if __name__ == "__main__":
    unittest.main()
