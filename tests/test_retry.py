"""A "too many requests" reply (HTTP 429) is tried again after a short wait, inside the call's own time limit.

Nothing is sent anywhere: the network call and the wait are replaced by fakes.
Run: python3 tests/test_retry.py
"""
import email.message, io, json, os, sys, unittest, urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "guards"))
import judge as j  # noqa: E402


def http_error(code, retry_after=None, body=b'{"error":"x"}'):
    h = email.message.Message()
    if retry_after is not None:
        h["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("https://example.invalid", code, "x", h, io.BytesIO(body))


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def ok():
    return Reply(json.dumps({"answers": {}}).encode())


class Retry(unittest.TestCase):
    def run_post(self, replies, timeout=120):
        with mock.patch.object(j, "api_key", return_value="k"), \
             mock.patch.object(j.urllib.request, "urlopen", side_effect=replies) as net, \
             mock.patch.object(j.time, "sleep") as sleep:
            try:
                out = j.post({"model": "m"}, timeout=timeout)
            except Exception as e:
                out = e
        return out, net.call_count, [c.args[0] for c in sleep.call_args_list]

    def test_429_then_answer_is_retried(self):
        out, tries, waits = self.run_post([http_error(429), ok()])
        self.assertEqual(out, {"answers": {}})
        self.assertEqual(tries, 2)
        self.assertEqual(waits, [j.RETRY_WAITS[0]])

    def test_gives_up_after_the_listed_waits(self):
        out, tries, waits = self.run_post([http_error(429)] * 10)
        self.assertIsInstance(out, j.JudgeUnavailable)
        self.assertIn("429", str(out))
        self.assertEqual(tries, len(j.RETRY_WAITS) + 1)
        self.assertEqual(waits, list(j.RETRY_WAITS))

    def test_no_wait_when_the_time_limit_is_too_short(self):
        out, tries, waits = self.run_post([http_error(429), ok()], timeout=3)
        self.assertIsInstance(out, j.JudgeUnavailable)
        self.assertEqual((tries, waits), (1, []))

    def test_service_asked_wait_is_used_when_longer(self):
        out, tries, waits = self.run_post([http_error(429, retry_after=7), ok()])
        self.assertEqual(waits, [7])

    def test_service_asked_wait_past_the_time_limit_is_not_waited(self):
        out, tries, waits = self.run_post([http_error(429, retry_after=600), ok()], timeout=20)
        self.assertIsInstance(out, j.JudgeUnavailable)
        self.assertEqual((tries, waits), (1, []))

    def test_other_errors_are_not_retried(self):
        out, tries, waits = self.run_post([http_error(400), ok()])
        self.assertIsInstance(out, j.ContentRejected)
        out2, tries2, waits2 = self.run_post([http_error(500), ok()])
        self.assertIsInstance(out2, j.JudgeUnavailable)
        self.assertEqual((tries, waits, tries2, waits2), (1, [], 1, []))

    def test_busy_service_codes_are_retried(self):
        for code in (502, 503, 504):
            out, tries, waits = self.run_post([http_error(code), ok()])
            self.assertEqual((out, tries), ({"answers": {}}, 2), code)

    def test_busy_through_every_retry_is_judge_busy_and_shared(self):
        stamp = os.path.join(self.tmp, "busy")
        with mock.patch.object(j, "BUSY_FILE", stamp):
            out, tries, _ = self.run_post([http_error(429)] * 10)
            self.assertIsInstance(out, j.JudgeBusy)
            self.assertTrue(os.path.exists(j.busy_path("m")))
            # the next call, from any hook, fails at once without asking the service
            out2, tries2, _ = self.run_post([ok()])
            self.assertIsInstance(out2, j.JudgeBusy)
            self.assertEqual(tries2, 0)
            os.utime(j.busy_path("m"), (0, 0))  # the quiet period is over: ask again
            out3, tries3, _ = self.run_post([ok()])
            self.assertEqual((out3, tries3), ({"answers": {}}, 1))

    def test_stamp_dated_in_the_future_is_ignored(self):
        stamp = os.path.join(self.tmp, "busy")
        with mock.patch.object(j, "BUSY_FILE", stamp):
            open(j.busy_path("m"), "w").close()
            os.utime(j.busy_path("m"), (4102444800, 4102444800))  # 2100: must not switch the check off for good
            out, tries, _ = self.run_post([ok()])
        self.assertEqual((out, tries), ({"answers": {}}, 1))

    def test_long_asked_wait_is_shared(self):
        stamp = os.path.join(self.tmp, "busy")
        with mock.patch.object(j, "BUSY_FILE", stamp):
            out, _, _ = self.run_post([http_error(429, retry_after=600)], timeout=20)
            self.assertIsInstance(out, j.JudgeBusy)
            self.assertTrue(os.path.exists(j.busy_path("m")))

    def test_busy_stamp_is_per_model(self):
        with mock.patch.object(j, "BUSY_FILE", os.path.join(self.tmp, "busy")):
            j.mark_busy("main/model")
            self.assertTrue(j.busy_recently("main/model"))
            self.assertFalse(j.busy_recently("backup/model"))

    def test_spending_limit_stops_every_model_for_a_while(self):
        limit = b'{"error":{"message":"Key limit exceeded (daily limit)","code":403}}'
        for code, body in ((403, limit), (402, b'{"error":{"message":"Insufficient credits"}}')):
            with mock.patch.object(j, "BUSY_FILE", os.path.join(self.tmp, f"busy{code}")):
                out, tries, waits = self.run_post([http_error(code, body=body), ok()])
                self.assertIsInstance(out, j.JudgeOverBudget, code)
                self.assertEqual((tries, waits), (1, []))  # not retried
                out2, tries2, _ = self.run_post([ok()])  # any hook, any model: no call while the stamp is fresh
                self.assertIsInstance(out2, j.JudgeOverBudget)
                self.assertEqual(tries2, 0)
                os.utime(j.busy_path(":budget"), (0, 0))  # the quiet period is over: ask again
                out3, tries3, _ = self.run_post([ok()])
                self.assertEqual((out3, tries3), ({"answers": {}}, 1))

    def test_other_403_is_an_outage_not_the_limit(self):
        with mock.patch.object(j, "BUSY_FILE", os.path.join(self.tmp, "busy")):
            out, tries, _ = self.run_post([http_error(403, body=b'{"error":{"message":"Forbidden"}}'), ok()])
            self.assertIsInstance(out, j.JudgeUnavailable)
            self.assertNotIsInstance(out, j.JudgeBusy)

    def test_reply_about_one_request_is_not_the_limit(self):
        body = b'{"error":{"message":"This request requires more credits, or fewer max_tokens"}}'
        with mock.patch.object(j, "BUSY_FILE", os.path.join(self.tmp, "busy")):
            out, _, _ = self.run_post([http_error(402, body=body), ok()])
            self.assertNotIsInstance(out, j.JudgeBusy)
            self.assertFalse(os.path.exists(j.busy_path(":budget")))  # other calls are not paused

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="dg-retry-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
