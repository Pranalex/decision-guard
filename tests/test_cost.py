#!/usr/bin/env python3
"""Cost: judge calls that are not needed are skipped, and every paid call is logged.

The judge is replaced by a fake that charges a fixed cost per call, so nothing is sent anywhere.
Run: python3 tests/test_cost.py
"""
import json, os, shutil, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("DECISION_GUARD_JUDGE_TEMP", "1")  # test repos live in temp folders
sys.path.insert(0, os.path.join(HERE, "..", "guards"))
import decision_guard as dg  # noqa: E402
import judge  # noqa: E402

CLAUDE_TMP = f"/private/tmp/claude-{os.getuid()}"
os.makedirs(CLAUDE_TMP, exist_ok=True)


class Skips(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="dg-cost-", dir="/tmp"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_docs_read_only_tools_judge_nothing(self):
        for t in ("guide", "read", "query", "export", "delete"):
            _, lines = dg.lines_for_tool("mcp__claude_ai_Claude_Docs__" + t, {"items": ["topic.index"], "query": "find the pricing section"})
            self.assertEqual(lines, [], t)

    def test_docs_write_tools_still_judged(self):
        for t in ("batch", "update", "create", "some_new_tool"):
            _, lines = dg.lines_for_tool("mcp__claude_ai_Claude_Docs__" + t, {"payload": "Database: Postgres, as the user decided"})
            self.assertTrue(lines, t)

    def test_notebook_code_cell_skipped_markdown_judged(self):
        code = {"notebook_path": "/x/a.ipynb", "cell_type": "code", "new_source": "import pandas as pd\ndf.head()"}
        md = {"notebook_path": "/x/a.ipynb", "cell_type": "markdown", "new_source": "We chose Postgres."}
        self.assertEqual(dg.lines_for_tool("NotebookEdit", code)[1], [])
        self.assertEqual(dg.lines_for_tool("NotebookEdit", md)[1], ["We chose Postgres."])

    def test_notebook_type_read_from_file_when_not_given(self):
        nb = os.path.join(self.tmp, "a.ipynb")
        json.dump({"cells": [{"id": "c1", "cell_type": "code", "source": []},
                             {"id": "m1", "cell_type": "markdown", "source": []}]}, open(nb, "w"))
        self.assertEqual(dg.lines_for_tool("NotebookEdit", {"notebook_path": nb, "cell_id": "c1", "new_source": "x = 1234"})[1], [])
        self.assertEqual(dg.lines_for_tool("NotebookEdit", {"notebook_path": nb, "cell_id": "m1", "new_source": "We chose Postgres."})[1],
                         ["We chose Postgres."])
        # unknown cell: judged, never silently skipped
        self.assertTrue(dg.lines_for_tool("NotebookEdit", {"notebook_path": nb, "cell_id": "zz", "new_source": "We chose Postgres."})[1])
        # insert after a code cell, no type given: the neighbour's type must not be used
        self.assertTrue(dg.lines_for_tool("NotebookEdit", {"notebook_path": nb, "cell_id": "c1", "edit_mode": "insert",
                                                           "new_source": "We chose Postgres."})[1])

    def test_notebook_without_cell_id_is_judged(self):
        nb = os.path.join(self.tmp, "old.ipynb")  # nbformat < 4.5: cells have no id
        json.dump({"cells": [{"cell_type": "code", "source": []}]}, open(nb, "w"))
        self.assertTrue(dg.lines_for_tool("NotebookEdit", {"notebook_path": nb, "new_source": "We chose Postgres."})[1])

    def test_symlink_from_temp_folder_to_real_doc_is_judged(self):
        real = os.path.join(self.tmp, "plan.md")
        open(real, "w").close()
        link_dir = tempfile.mkdtemp(prefix="dgtest-", dir=CLAUDE_TMP)
        try:
            link = os.path.join(link_dir, "plan.md")
            os.symlink(real, link)
            self.assertTrue(dg.lines_for_tool("Write", {"file_path": link, "content": "We will use Postgres."})[1])
            # and the other way: a doc in the repo that links into the temp folder
            target = os.path.join(link_dir, "t.md")
            open(target, "w").close()
            repo_link = os.path.join(self.tmp, "decisions.md")
            os.symlink(target, repo_link)
            self.assertTrue(dg.lines_for_tool("Write", {"file_path": repo_link, "content": "We will use Postgres."})[1])
        finally:
            shutil.rmtree(link_dir, ignore_errors=True)

    def test_temp_folders_skipped_cache_skipped_docs_judged(self):
        real_roots = dg.TEMP_ROOTS
        os.environ.pop("DECISION_GUARD_JUDGE_TEMP")
        try:
            dg.TEMP_ROOTS = dg._temp_roots()  # as installed: temp folders are working files, not records
        finally:
            os.environ["DECISION_GUARD_JUDGE_TEMP"] = "1"
        try:
            ti = {"content": "We will use Postgres for storage."}
            for p in (CLAUDE_TMP + "/p/s/scratchpad/n.md", "/tmp/claude-lookalike/n.md", "/private/tmp/x/n.md",
                      os.path.join(tempfile.gettempdir(), "n.md"), os.path.join(self.tmp, "plan.md")):
                self.assertEqual(dg.lines_for_tool("Write", {**ti, "file_path": p})[1], [], p)
            cache = os.path.expanduser("~/.claude/projects/-x/session/tool-results/n.md")  # Claude's own storage
            self.assertEqual(dg.lines_for_tool("Write", {**ti, "file_path": cache})[1], [])
            doc = os.path.expanduser("~/no-such-project-dg/plan.md")  # a real project folder
            self.assertTrue(dg.lines_for_tool("Write", {**ti, "file_path": doc})[1])
            mem = os.path.expanduser("~/.claude/projects/-x/memory/note.md")  # auto-memory is a real doc
            self.assertTrue(dg.lines_for_tool("Write", {**ti, "file_path": mem})[1])
            self.assertFalse(dg.is_temp("/tmpfoo/n.md"))  # only the temp folders themselves
            for bad in (os.path.expanduser("~"), os.path.dirname(os.path.expanduser("~"))):
                old = os.environ.pop("DECISION_GUARD_JUDGE_TEMP"), os.environ.get("TMPDIR")
                os.environ["TMPDIR"] = bad  # a temp setting pointing at home must not switch the guard off there
                try:
                    roots = dg._temp_roots()
                finally:
                    os.environ["DECISION_GUARD_JUDGE_TEMP"] = old[0]
                    if old[1] is None:
                        os.environ.pop("TMPDIR")
                    else:
                        os.environ["TMPDIR"] = old[1]
                self.assertNotIn(bad, roots)
                self.assertFalse(any(os.path.expanduser("~").startswith(r + "/") for r in roots))
            # a link from a real project folder into a temp folder is still judged
            home_dir = tempfile.mkdtemp(prefix="dgtest-", dir=os.path.expanduser("~"))
            try:
                link = os.path.join(home_dir, "decisions.md")
                os.symlink(os.path.join(self.tmp, "t.md"), link)
                self.assertTrue(dg.lines_for_tool("Write", {**ti, "file_path": link})[1])
                # and the shell watch skips a temp folder but not a project folder
                open(os.path.join(self.tmp, "a.md"), "w").close()
                open(os.path.join(home_dir, "b.md"), "w").close()
                self.assertEqual(list(dg.scan([self.tmp])), [])
                self.assertIn(os.path.join(home_dir, "b.md"), dg.scan([home_dir]))
            finally:
                shutil.rmtree(home_dir, ignore_errors=True)
        finally:
            dg.TEMP_ROOTS = real_roots


class Shortened(unittest.TestCase):
    """A line cut from a line the same change removed is noted with its original; nothing is dropped here."""
    OLD = ("- [Threads](threads.md) - settled 10-15, updated 10-26: Thread then Session then Branch; topics global; "
           "threads span repos\n- [Cache](cache.md) - proposal: maybe Redis or SQLite for the cache\n")

    def setUp(self):
        dg.SHORTENED.clear()

    def test_cut_lines_noted_with_their_original(self):
        new = ("- [Threads](threads.md) - settled 10-15, updated 10-26: Thread then Session then Branch; topics global\n"
               "- [Cache](cache.md) - Redis for the cache\n")
        got = dg.lines_for_tool("Edit", {"file_path": "/nonexistent/memory/MEMORY.md", "old_string": self.OLD,
                                         "new_string": new})[1]
        self.assertEqual(got, new.splitlines())  # still judged unless the model says they say the same
        self.assertEqual(dg.SHORTENED[dg.fkey(new.splitlines()[1])], self.OLD.splitlines()[1])
        dg.SHORTENED.clear()
        self.assertEqual(dg.new_lines_shell(new, self.OLD), new.splitlines())
        self.assertEqual(len(dg.SHORTENED), 2)

    def test_new_words_not_noted(self):
        dg.new_lines_shell("- [Cache](cache.md) - Valkey for the cache\n", self.OLD)
        self.assertEqual(dg.SHORTENED, {})

    def test_line_kept_elsewhere_is_no_source(self):
        dg.new_lines_shell(self.OLD + "Redis for the cache\n", self.OLD)
        self.assertEqual(dg.SHORTENED, {})


class CostLog(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="dg-cost-", dir="/tmp"))
        dg.STATE = self.tmp
        self.tp = os.path.join(self.tmp, "sess1234.jsonl")
        with open(self.tp, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "use postgres"}}) + "\n")
        self.real = judge.judge
        self.calls = 0
        self.real_backup, dg.BACKUP_MODEL = dg.BACKUP_MODEL, None  # backup model: see class Backup
        dg.OK_FILE[0] = None  # memory of lines judged OK: see class Remembered

    def tearDown(self):
        judge.judge = self.real
        dg.BACKUP_MODEL = self.real_backup
        shutil.rmtree(self.tmp, ignore_errors=True)

    def logged(self):
        return [json.loads(l) for l in open(os.path.join(self.tmp, "log.jsonl"))]

    def test_paid_calls_logged_with_files(self):
        def fake(convo, lines, **k):
            self.calls += 1
            return [("OK", 0.1)] * len(lines), 0.01
        judge.judge = fake
        lines = [f"line number {i} here" for i in range(45)]  # 2 calls of up to 30
        dg.find_rot(self.tp, lines, "Write", files=["/a/plan.md"])
        r = self.logged()[-1]
        self.assertEqual((r["calls"], round(r["cost"], 4), r["files"], r["lines"]), (2, 0.02, ["/a/plan.md"], 45))

    def test_time_stamp_fields_not_sent(self):
        sent = []

        def fake(convo, lines, **k):
            sent.extend(lines)
            return [("OK", 0.1)] * len(lines), 0.01
        judge.judge = fake
        stamps = ["updated: 2026-12-04T19:39", "- **Last updated:** 2026-12-04", "created: 2026-11-30 10:00 UTC"]
        judged = ["Launch: 2026-12-10", "Date: 2026-12-04", "updated: 2026-12-04, the team picked Postgres"]
        dg.find_rot(self.tp, stamps + judged, "bash: notes.md")
        self.assertEqual(sent, judged)
        self.assertEqual(dg.find_rot(self.tp, stamps, "Write"), ([], 0.0))  # nothing left: no call at all

    def test_cost_logged_even_when_judging_fails_partway(self):
        def fake(convo, lines, **k):
            self.calls += 1
            if self.calls == 2:
                raise judge.JudgeUnavailable("network down")
            return [("OK", 0.1)] * len(lines), 0.01
        judge.judge = fake
        with self.assertRaises(judge.JudgeUnavailable):
            dg.find_rot(self.tp, [f"line number {i} here" for i in range(45)], "Write", files=["/a/plan.md"])
        r = self.logged()[-1]
        self.assertEqual((r["calls"], round(r["cost"], 4), r["lines"]), (1, 0.01, 0))
        self.assertIn("failed", r)


class Remembered(CostLog):
    """A line judged OK is not paid for again in the same session, until the user says something new."""

    def setUp(self):
        super().setUp()
        dg.OK_FILE[0] = os.path.join(self.tmp, "judged-ok.txt")
        self.block = set()

        def fake(convo, lines, **k):
            self.calls += 1
            return [("BLOCK" if l in self.block else "OK", 0.9) for l in lines], 0.01
        judge.judge = fake

    def tearDown(self):
        dg.OK_FILE[0] = None
        super().tearDown()

    def say(self, text):
        with open(self.tp, "a") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")

    def test_same_lines_judged_once(self):
        lines = ["Storage: Postgres", "Cache: none for now"]
        dg.find_rot(self.tp, lines, "bash: a.md")
        dg.find_rot(self.tp, lines, "bash: a.md")
        dg.find_rot(self.tp, list(reversed(lines)) + ["Queue: Redis"], "bash: b.md")
        self.assertEqual(self.calls, 2)  # the third call judged only the new line
        self.assertEqual(self.logged()[-1]["lines"], 1)
        self.assertEqual(self.logged()[-1]["already_ok"], 2)

    def test_judged_again_after_the_user_says_something(self):
        dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
        self.say("actually, no postgres")
        dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
        self.assertEqual(self.calls, 2)

    def test_judged_again_after_a_question_box_answer(self):
        dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
        with open(self.tp, "a") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "q1", "content": "The user answered: SQLite"}]}}) + "\n")
        dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
        self.assertEqual(self.calls, 2)

    def test_flagged_lines_are_judged_every_time(self):
        self.block = {"Storage: Postgres"}
        for _ in range(2):
            rot, _ = dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
            self.assertEqual([ln for ln, _ in rot], ["Storage: Postgres"])
        self.assertEqual(self.calls, 2)

    def test_lines_not_judged_are_not_remembered(self):
        def down(convo, lines, **k):
            raise judge.JudgeUnavailable("network down")
        judge.judge = down
        with self.assertRaises(judge.JudgeUnavailable):
            dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
        self.assertEqual(dg.judged_ok(dg.user_mark(dg.conversation(self.tp))), set())

    def test_left_over_lines_are_not_remembered(self):
        left = []
        lines = [f"line number {i} here" for i in range(dg.MAX_LINES + 5)]
        dg.find_rot(self.tp, lines, "bash: x.md", leftover=left)
        self.assertEqual(len(left), 5)
        calls = self.calls
        dg.find_rot(self.tp, lines, "bash: x.md", leftover=[])
        self.assertEqual(self.calls, calls + 1)  # only the 5 left over were sent
        self.assertEqual(self.logged()[-1]["lines"], 5)

    def test_sessions_do_not_share_memory(self):
        dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
        dg.OK_FILE[0] = os.path.join(self.tmp, "other-session-ok.txt")
        dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
        self.assertEqual(self.calls, 2)


class CompareShortened(CostLog):
    """The model compares a cut line with its original: same -> through; claims more or no answer -> usual check."""

    def setUp(self):
        super().setUp()
        dg.SHORTENED.clear()
        self.real_compare, self.judged = judge.compare, []

        def fake(convo, lines, **k):
            self.judged.extend(lines)
            return [("OK", 0.1)] * len(lines), 0.01
        judge.judge = fake

    def tearDown(self):
        judge.compare = self.real_compare
        dg.SHORTENED.clear()
        super().tearDown()

    def test_same_goes_through_claims_more_is_judged(self):
        dg.SHORTENED.update({dg.fkey("Redis for the cache"): "maybe Redis or SQLite for the cache",
                             dg.fkey("Postgres 16 chosen"): "Postgres 16 chosen by the user"})
        judge.compare = lambda pairs, **k: ([0.9 if p[0].startswith("Redis") else 0.1 for p in pairs], 0.001)
        dg.find_rot(self.tp, ["Redis for the cache", "Postgres 16 chosen", "Queue: Kafka"], "Edit")
        self.assertEqual(self.judged, ["Redis for the cache", "Queue: Kafka"])
        self.assertEqual(self.logged()[-2]["same"], 1)

    def test_no_answer_means_judged(self):
        dg.SHORTENED[dg.fkey("Redis for the cache")] = "maybe Redis or SQLite for the cache"

        def down(pairs, **k):
            raise judge.JudgeUnavailable("network down")
        judge.compare = down
        dg.find_rot(self.tp, ["Redis for the cache"], "Edit")
        self.assertEqual(self.judged, ["Redis for the cache"])

    def test_all_same_no_judge_call(self):
        dg.SHORTENED[dg.fkey("Postgres 16 chosen")] = "Postgres 16 chosen by the user"
        judge.compare = lambda pairs, **k: ([0.1] * len(pairs), 0.001)
        self.assertEqual(dg.find_rot(self.tp, ["Postgres 16 chosen"], "Edit"), ([], 0.001))
        self.assertEqual(self.judged, [])


class Busy(CostLog):
    """The service turns calls away (HTTP 429) partway through: an outage, never "write smaller pieces"."""

    def busy_after(self, n, block=()):
        def fake(convo, lines, **k):
            self.calls += 1
            if self.calls > n:
                raise judge.JudgeBusy("HTTP 429: rate limit")
            return [("BLOCK" if l in block else "OK", 0.9) for l in lines], 0.01
        judge.judge = fake

    def test_write_busy_partway_nothing_flagged_fails_open(self):
        self.busy_after(1)
        with self.assertRaises(judge.JudgeBusy):  # main() lets it through with a warning and queues the lines
            dg.find_rot(self.tp, [f"line number {i} here" for i in range(45)], "Write")

    def test_write_busy_partway_flagged_lines_still_denied(self):
        self.busy_after(1, block={"line number 3 here"})
        rot, _ = dg.find_rot(self.tp, [f"line number {i} here" for i in range(45)], "Write")
        self.assertEqual([ln for ln, _ in rot], ["line number 3 here"])
        self.assertIn("busy", self.logged()[-1])

    def test_shell_busy_partway_keeps_judged_part(self):
        self.busy_after(1)
        left = []
        rot, _ = dg.find_rot(self.tp, [f"line number {i} here" for i in range(45)], "bash: x.md", leftover=left)
        self.assertEqual((rot, len(left), self.logged()[-1]["lines"]), ([], 15, 30))

    def test_queued_lines_keep_their_tries_when_busy(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        doc = os.path.join(repo, "a.md")
        open(doc, "w").write("# A\nPending: rollout plan agreed\n")
        d = dg.session_dir("s1")
        dg.add_pending(d, [{"line": "Pending: rollout plan agreed", "path": doc, "t": __import__("time").time(),
                            "tries": 1}])
        self.busy_after(0)
        data = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s1", "tool_use_id": "t1",
                "cwd": repo, "transcript_path": self.tp, "tool_input": {"command": "true"}}
        for _ in range(5):  # five commands while the service is busy: the line is never given up on
            with self.assertRaises(judge.JudgeBusy):
                dg.bash_post(data)
        self.assertEqual([e["tries"] for e in dg.load(d, "pending.json", [])], [1])


class Outage(CostLog):
    """The connection drops, or the service fails, partway through: an outage too. Only a write whose calls were
    answered at normal speed until the time ran out is too big."""

    LINES = [f"line number {i} here" for i in range(45)]

    def setUp(self):
        super().setUp()
        self.clock, self.real_time = [0.0], dg.time
        clock = self.clock

        class Clock:  # each fake call moves the time on by itself
            def __getattr__(self, name):
                return getattr(self_time, name)

            @staticmethod
            def time():
                return self_time.time() + clock[0]
        self_time = self.real_time
        dg.time = Clock()

    def tearDown(self):
        dg.time = self.real_time
        super().tearDown()

    def calls_take(self, *steps, block=()):
        """steps: (seconds the call takes, error or None), one per call; the last one repeats."""
        self.calls = self.clock[0] = 0

        def fake(convo, lines, **k):
            secs, err = steps[min(self.calls, len(steps) - 1)]
            self.calls += 1
            self.clock[0] += secs
            if err:
                raise err
            return [("BLOCK" if l in block else "OK", 0.9) for l in lines], 0.01
        judge.judge = fake

    def test_write_dropped_partway_is_never_too_big(self):
        for err in (judge.JudgeDropped("network: reset"), judge.JudgeUnavailable("HTTP 500: oops")):
            self.calls_take((2, None), (1, err))
            with self.assertRaises(judge.JudgeUnavailable) as cm:  # main(): let through with a warning, queued
                dg.find_rot(self.tp, self.LINES, "Write")
            self.assertIs(cm.exception, err)

    def test_write_dropped_partway_flagged_lines_still_denied(self):
        for err in (judge.JudgeDropped("network: reset"), judge.JudgeUnavailable("HTTP 500: oops")):
            self.calls_take((2, None), (1, err), block={"line number 3 here"})
            rot, _ = dg.find_rot(self.tp, self.LINES, "Write")
            self.assertEqual([ln for ln, _ in rot], ["line number 3 here"])

    def test_shell_dropped_partway_keeps_judged_part(self):
        self.calls_take((2, None), (1, judge.JudgeUnavailable("HTTP 500: oops")))
        left = []
        rot, _ = dg.find_rot(self.tp, self.LINES, "bash: x.md", leftover=left)
        self.assertEqual((rot, len(left), self.logged()[-1]["lines"]), ([], 15, 30))

    def test_hung_call_is_an_outage(self):  # the call had plenty of time and never answered
        self.calls_take((2, None), (68, judge.JudgeTimeout("network: The read operation timed out")))
        with self.assertRaises(judge.JudgeTimeout):
            dg.find_rot(self.tp, self.LINES, "Write")

    def test_slow_call_that_used_up_the_time_is_an_outage(self):
        self.calls_take((68, None))
        with self.assertRaises(judge.JudgeTimeout):
            dg.find_rot(self.tp, self.LINES, "Write")
        self.calls_take((68, None), block={"line number 3 here"})
        rot, _ = dg.find_rot(self.tp, self.LINES, "Write")
        self.assertEqual([ln for ln, _ in rot], ["line number 3 here"])

    def test_too_big_for_the_time_is_still_refused(self):
        many = [f"line number {i} here" for i in range(300)]
        self.calls_take((9, None))  # 8 calls answered at normal speed, the time is up
        with self.assertRaises(judge.ContentRejected):
            dg.find_rot(self.tp, many, "Write")
        # the same, with the last call cut short by the time limit
        self.calls_take(*[(9, None)] * 7, (7, judge.JudgeTimeout("network: The read operation timed out")))
        with self.assertRaises(judge.ContentRejected):
            dg.find_rot(self.tp, many, "Write")

    def test_queued_lines_keep_their_tries_when_dropped(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        doc = os.path.join(repo, "a.md")
        open(doc, "w").write("# A\nPending: rollout plan agreed\n")
        d = dg.session_dir("s1")
        dg.add_pending(d, [{"line": "Pending: rollout plan agreed", "path": doc, "t": dg.time.time(), "tries": 1}])
        self.calls_take((0, judge.JudgeDropped("network: reset")))
        data = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s1", "tool_use_id": "t1",
                "cwd": repo, "transcript_path": self.tp, "tool_input": {"command": "true"}}
        for _ in range(5):  # five commands while the network is down: the line is never given up on
            with self.assertRaises(judge.JudgeDropped):
                dg.bash_post(data)
        self.assertEqual([e["tries"] for e in dg.load(d, "pending.json", [])], [1])


class OverBudget(CostLog):
    """The key's spending limit is reached: nothing is given up on, and nothing asks the service again for a while."""

    def test_queued_lines_keep_their_tries(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        doc = os.path.join(repo, "a.md")
        open(doc, "w").write("# A\nPending: rollout plan agreed\n")
        d = dg.session_dir("s1")
        dg.add_pending(d, [{"line": "Pending: rollout plan agreed", "path": doc, "t": __import__("time").time(),
                            "tries": 1}])

        def fake(convo, lines, **k):
            self.calls += 1
            raise judge.JudgeOverBudget("HTTP 403: Key limit exceeded (daily limit)")
        judge.judge = fake
        data = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s1", "tool_use_id": "t1",
                "cwd": repo, "transcript_path": self.tp, "tool_input": {"command": "true"}}
        for _ in range(5):
            with self.assertRaises(judge.JudgeOverBudget):
                dg.bash_post(data)
        self.assertEqual([e["tries"] for e in dg.load(d, "pending.json", [])], [1])

    def test_backup_not_asked(self):
        asked = []

        def fake(convo, lines, model=None, **k):
            asked.append(model)
            raise judge.JudgeOverBudget("HTTP 403: Key limit exceeded")
        judge.judge = fake
        dg.BACKUP_MODEL = "b/backup"
        with self.assertRaises(judge.JudgeOverBudget):
            dg.find_rot(self.tp, ["Storage: Postgres"], "Write")
        self.assertEqual(asked, [dg.MODEL])  # same key: the backup would be refused too


class Backup(CostLog):
    """The backup model answers when the main one is busy, down or unreachable; never when it refused the content."""

    def setUp(self):
        super().setUp()
        dg.BACKUP_MODEL = "backup/model"
        self.models = []

    def main_fails(self, err):
        def fake(convo, lines, model=None, **k):
            self.models.append(model)
            if model == dg.MODEL:
                raise err
            return [("BLOCK" if "Decision" in l else "OK", 0.9) for l in lines], 0.01
        judge.judge = fake

    def test_busy_or_down_main_goes_to_backup(self):
        for err in (judge.JudgeBusy("HTTP 429"), judge.JudgeUnavailable("HTTP 503"),
                    judge.JudgeUnavailable("network: timed out")):
            self.models = []
            self.main_fails(err)
            rot, _ = dg.find_rot(self.tp, ["Decision: we use Mongo", "a fact line here"], "Write")
            self.assertEqual(([ln for ln, _ in rot], self.models), (["Decision: we use Mongo"],
                                                                    [dg.MODEL, "backup/model"]), err)
            r = self.logged()[-1]
            self.assertEqual((r["backup_calls"], r["backup_model"]), (1, "backup/model"))

    def test_refused_content_never_goes_to_backup(self):
        self.main_fails(judge.ContentRejected("HTTP 400: bad request"))
        with self.assertRaises(judge.ContentRejected):
            dg.find_rot(self.tp, ["Decision: we use Mongo"], "Write")
        self.assertEqual(self.models, [dg.MODEL])

    def test_no_key_never_goes_to_backup(self):
        self.main_fails(judge.JudgeUnavailable("no OpenRouter API key (...)"))
        with self.assertRaises(judge.JudgeUnavailable):
            dg.find_rot(self.tp, ["Decision: we use Mongo"], "Write")
        self.assertEqual(self.models, [dg.MODEL])

    def test_both_busy_is_busy(self):
        def fake(convo, lines, model=None, **k):
            raise judge.JudgeBusy(f"HTTP 429 from {model}")
        judge.judge = fake
        with self.assertRaises(judge.JudgeBusy):
            dg.find_rot(self.tp, ["Decision: we use Mongo"], "Write")

    def test_mistyped_backup_name_is_an_outage_not_a_block(self):
        def fake(convo, lines, model=None, **k):
            if model == dg.MODEL:
                raise judge.JudgeBusy("HTTP 429")
            raise judge.ContentRejected("HTTP 400: model backup/model does not exist")
        judge.judge = fake
        with self.assertRaises(judge.JudgeUnavailable) as cm:
            dg.find_rot(self.tp, ["Decision: we use Mongo"], "Write")
        self.assertNotIsInstance(cm.exception, judge.ContentRejected)

    def test_cost_logged_even_when_judging_fails_partway(self):  # with a backup, the backup finishes the write
        def fake(convo, lines, model=None, **k):
            self.calls += 1
            if self.calls == 2:
                raise judge.JudgeUnavailable("network down")
            return [("OK", 0.1)] * len(lines), 0.01
        judge.judge = fake
        dg.find_rot(self.tp, [f"line number {i} here" for i in range(45)], "Write", files=["/a/plan.md"])
        r = self.logged()[-1]
        self.assertEqual((r["calls"], r["lines"], r["backup_calls"]), (2, 45, 1))

    def test_backup_setting(self):
        import subprocess
        code = "import decision_guard as d; print(d.BACKUP_MODEL)"
        env = {k: v for k, v in os.environ.items() if "BACKUP_MODEL" not in k}
        run = lambda **e: subprocess.run([sys.executable, "-c", code], cwd=os.path.join(HERE, "..", "guards"),
                                         env={**env, **e}, capture_output=True, text=True).stdout.strip()
        self.assertEqual(run(), judge.DEFAULT_BACKUP_MODEL)
        self.assertEqual(run(CLAUDE_PLUGIN_OPTION_BACKUP_MODEL="x/plugin"), "x/plugin")
        self.assertEqual(run(DECISION_GUARD_BACKUP_MODEL="y/env", CLAUDE_PLUGIN_OPTION_BACKUP_MODEL="x/p"), "y/env")
        self.assertEqual(run(CLAUDE_PLUGIN_OPTION_BACKUP_MODEL="none"), "None")


if __name__ == "__main__":
    unittest.main()
