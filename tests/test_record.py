#!/usr/bin/env python3
"""Decision record: the judge hands back each line's answers.

The judge call is replaced by a fake, so nothing is sent anywhere.
Run: python3 tests/test_record.py
"""
import glob, time, multiprocessing, os, shutil, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("DECISION_GUARD_JUDGE_TEMP", "1")  # test repos live in temp folders
sys.path.insert(0, os.path.join(HERE, "..", "guards"))
import judge  # noqa: E402
import decision_guard as dg  # noqa: E402


def answers(claim, labeled, user_said, block):
    yn = lambda p: {"probabilities": {"yes": p, "no": 1 - p}}
    return {"l0_claims_choice": yn(claim), "l0_labeled": yn(labeled), "l0_user_said": yn(user_said),
            "l0_verdict": {"probabilities": {"BLOCK": block, "OK": 1 - block}}}


class JudgeDetail(unittest.TestCase):
    def setUp(self):
        self.post = judge.post
        judge.post = lambda body, timeout=120: {"answers": answers(.9, .05, .95, .1), "usage": {"cost": 0}}

    def tearDown(self):
        judge.post = self.post

    def test_detail_gives_each_lines_answers(self):
        res, _ = judge.judge("USER: one door", ["One door for everything"], detail=True)
        self.assertEqual(res[0][0], "OK")
        self.assertEqual(res[0][2], {"claim": .9, "labeled": .05, "user_said": .95})

    def test_without_detail_results_unchanged(self):
        res, _ = judge.judge("USER: one door", ["One door for everything"])
        self.assertEqual(len(res[0]), 2)

    def test_detail_per_line_path(self):
        judge.post = lambda body, timeout=120: {"answers": {k[3:]: v for k, v in answers(.9, .05, .95, .1).items()},
                                                "usage": {"cost": 0}}
        res, _ = judge.judge("USER: one door", ["One door for everything"], batched=False, detail=True)
        self.assertEqual(res[0][2], {"claim": .9, "labeled": .05, "user_said": .95})

    def test_judge_any_passes_detail_to_both_models(self):
        res, _, m = judge.judge_any("USER: one door", ["One door for everything"], detail=True)
        self.assertEqual(len(res[0]), 3)
        calls = []
        def fake(c, l, model=None, **k):
            calls.append((model, k.get("detail")))
            if model == "main":
                raise judge.JudgeUnavailable("down")
            return [("OK", 0, {})], 0
        real, judge.judge = judge.judge, fake
        try:
            judge.judge_any("c", ["x"], model="main", backup="bak", detail=True)
        finally:
            judge.judge = real
        self.assertEqual(calls, [("main", True), ("bak", True)])


def save_many(state, rd, doc, n):
    """Child process: save 50 entries one at a time."""
    dg.STATE = state
    for i in range(50):
        dg.record_save(rd, [dg.record_entry(f"Decision {n}-{i}", doc, "s", .95)])


def hold_lock(rdir, secs, ready):
    """Child process: hold the record lock for a while."""
    import fcntl
    f = open(os.path.join(rdir, ".lock"), "w")
    fcntl.flock(f, fcntl.LOCK_EX)
    ready.set()
    time.sleep(secs)


def git(*args, cwd):
    subprocess.run(["git"] + list(args), cwd=cwd, check=True, capture_output=True)


class RecordStorage(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.old_state = dg.STATE
        dg.STATE = os.path.join(self.tmp, "state")
        self.repo = os.path.join(self.tmp, "repo")
        self.plain_dir = os.path.join(self.tmp, "plain")
        os.makedirs(os.path.join(self.repo, "docs"))
        os.makedirs(self.plain_dir)
        git("init", "-b", "main", cwd=self.repo)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "start", cwd=self.repo)

    def tearDown(self):
        dg.STATE = self.old_state
        shutil.rmtree(self.tmp, ignore_errors=True)

    def doc(self, rel):
        return os.path.join(self.repo, rel)

    def add_worktree(self, name):
        wt = os.path.join(self.tmp, name)
        git("worktree", "add", "-b", name, wt, cwd=self.repo)
        os.makedirs(os.path.join(wt, "docs"), exist_ok=True)
        return wt

    def saved_record(self, lines):
        rd = dg.record_dir(self.doc("docs/plan.md"))
        dg.record_save(rd, [dg.record_entry(x, self.doc("docs/plan.md"), "abcdef123456", .95) for x in lines])
        return rd

    def test_worktrees_share_one_record(self):
        wt = self.add_worktree("feature")
        self.assertEqual(dg.record_dir(self.doc("docs/plan.md")), dg.record_dir(os.path.join(wt, "docs/plan.md")))
        self.assertEqual(dg.record_dir(self.doc("docs/plan.md")), os.path.join(self.repo, ".git", "decision-guard"))

    def test_no_record_outside_git(self):
        self.assertIsNone(dg.record_dir(os.path.join(self.plain_dir, "notes.md")))

    def test_saved_entry_has_tags(self):
        rd = dg.record_dir(self.doc("docs/plan.md"))
        dg.record_save(rd, [dg.record_entry("One door for everything", self.doc("docs/plan.md"), "abcdef123456", .95)])
        e = dg.record_load(rd)[0]
        self.assertEqual((e["rel"], e["branch"], e["session"], e["key"]),
                         ("docs/plan.md", "main", "abcdef12", "One door for everything"))
        self.assertEqual(e["worktree"], self.repo)

    def test_record_changed_outside_guard_is_set_aside(self):
        rd = self.saved_record(["One door for everything"])
        with open(os.path.join(rd, "decisions.jsonl"), "a") as f:
            f.write('{"key": "Two doors", "line": "Two doors"}\n')
        self.assertEqual(dg.record_load(rd), [])
        self.assertTrue(glob.glob(os.path.join(rd, "decisions.jsonl.set-aside-*")))
        self.assertNotIn(rd, dg._record_hashes())

    def test_parallel_saves_keep_every_entry(self):
        rd = dg.record_dir(self.doc("docs/plan.md"))
        procs = [multiprocessing.Process(target=save_many, args=(dg.STATE, rd, self.doc("docs/plan.md"), n))
                 for n in range(2)]
        [p.start() for p in procs]
        [p.join() for p in procs]
        self.assertEqual(len(dg.record_load(rd)), 100)

    def test_record_keeps_newest(self):
        rd = dg.record_dir(self.doc("docs/plan.md"))
        dg.record_save(rd, [dg.record_entry(f"Decision {i}", self.doc("docs/plan.md"), "s", .95)
                            for i in range(dg.RECORD_MAX + 10)])
        kept = dg.record_load(rd)
        self.assertEqual((len(kept), kept[0]["line"]), (dg.RECORD_MAX, "Decision 10"))

    def test_missing_record_is_empty(self):
        self.assertEqual(dg.record_load(dg.record_dir(self.doc("docs/plan.md"))), [])

    def test_many_entries_cost_few_git_calls(self):
        calls = []
        real = dg.git_out
        dg.git_out = lambda *a, **k: calls.append(a) or real(*a, **k)
        try:
            dg._WHERE.clear()
            for i in range(200):
                dg.record_entry(f"Decision {i}", self.doc("docs/plan.md"), "s", .95)
        finally:
            dg.git_out = real
        self.assertLessEqual(len(calls), 3)

    def test_unwritable_record_folder_degrades(self):
        rd = dg.record_dir(self.doc("docs/plan.md"))
        os.makedirs(rd)
        os.chmod(rd, 0o500)
        self.addCleanup(lambda: os.path.isdir(rd) and os.chmod(rd, 0o700))
        dg.record_save(rd, [dg.record_entry("One door", self.doc("docs/plan.md"), "s", .95)])
        self.assertEqual(dg.record_load(rd), [])
        self.assertEqual([f for f in os.listdir(rd) if f.endswith(".tmp")], [])

    def test_busy_lock_does_not_hang(self):
        rd = self.saved_record(["One door for everything"])
        ready = multiprocessing.Event()
        p = multiprocessing.Process(target=hold_lock, args=(rd, 6, ready))
        p.start()
        try:
            self.assertTrue(ready.wait(10))
            t0 = time.time()
            self.assertEqual(dg.record_load(rd), [])
            dg.record_save(rd, [dg.record_entry("Two doors", self.doc("docs/plan.md"), "s", .95)])
            self.assertLess(time.time() - t0, 6)
        finally:
            p.terminate()
            p.join()
        self.assertEqual(len(dg.record_load(rd)), 1)  # the skipped save left the record as it was

    def test_failed_final_hash_write_keeps_record(self):
        rd = self.saved_record(["One door for everything"])
        real, n = dg._hash_write, [0]

        def flaky(*a):
            n[0] += 1
            if n[0] == 2:
                raise OSError("disk full")
            return real(*a)
        dg._hash_write = flaky
        try:
            dg.record_save(rd, [dg.record_entry("Two doors", self.doc("docs/plan.md"), "s", .95)])
        finally:
            dg._hash_write = real
        self.assertEqual([e["line"] for e in dg.record_load(rd)], ["One door for everything", "Two doors"])
        self.assertFalse(glob.glob(os.path.join(rd, "decisions.jsonl.set-aside-*")))

    def test_failed_replace_keeps_old_record(self):
        rd = self.saved_record(["One door for everything"])
        real = os.replace

        def boom(src, dst):
            if dst.endswith("decisions.jsonl"):
                raise OSError("no")
            return real(src, dst)
        os.replace = boom
        try:
            dg.record_save(rd, [dg.record_entry("Two doors", self.doc("docs/plan.md"), "s", .95)])
        finally:
            os.replace = real
        self.assertEqual([e["line"] for e in dg.record_load(rd)], ["One door for everything"])
        self.assertFalse(glob.glob(os.path.join(rd, "decisions.jsonl.set-aside-*")))

    def test_rel_of_doc_in_folder_not_made_yet(self):
        e = dg.record_entry("One door", self.doc("new/sub/plan.md"), "s", .95)
        self.assertEqual(e["rel"], "new/sub/plan.md")


if __name__ == "__main__":
    unittest.main()
