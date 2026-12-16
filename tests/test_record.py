#!/usr/bin/env python3
"""Decision record: the judge hands back each line's answers.

The judge call is replaced by a fake, so nothing is sent anywhere.
Run: python3 tests/test_record.py
"""
import os, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("DECISION_GUARD_JUDGE_TEMP", "1")  # test repos live in temp folders
sys.path.insert(0, os.path.join(HERE, "..", "guards"))
import judge  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
