import threading
import unittest
from datetime import datetime, timedelta, timezone

from kerjaradar.browser import ChallengeDetected, LoginRequired
from kerjaradar.collector import CollectionCancelled, CollectionTimeout, NoJobCardsFound
from kerjaradar.runner import InvalidRunRequest, LoginActive, RunActive, RunNotActive, RunTooSoon

from tests.helpers import ScriptedCollector, ServicesFixture, job, wait_for


class RunnerTestCase(unittest.TestCase):
    script: dict = {}
    overrides: dict = {}

    def setUp(self):
        self.collector = ScriptedCollector(dict(self.script))
        self.fx = ServicesFixture(self.collector, **self.overrides)
        self.services = self.fx.services
        self.store = self.services.store
        self.runner = self.services.runner

    def tearDown(self):
        self.fx.close()

    def search(self, keywords, **extra):
        return self.store.create_search({"name": keywords.title(), "keywords": keywords, **extra})

    def run_and_wait(self, **request):
        run = self.runner.start(**request)
        self.assertTrue(self.runner.wait_idle(5), "run did not finish")
        return self.store.get_run(run["id"])


class RunFlowTests(RunnerTestCase):
    script = {
        "backend": [job("1"), job("2", title="Senior Backend Engineer")],
        "data": [job("2"), job("3", title="Data Engineer")],
    }

    def test_completed_run_stores_jobs_and_marks_new_once(self):
        self.search("backend", preferences={"preferred_roles": ["backend"]})
        self.search("data")
        run = self.run_and_wait()
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["trigger"], "api")
        self.assertEqual([item["status"] for item in run["items"]], ["completed", "completed"])
        self.assertEqual([(item["found"], item["new"]) for item in run["items"]], [(2, 2), (2, 2)])
        self.assertEqual(run["totals"], {"found": 3, "new": 3})
        self.assertEqual(self.store.get_session_state()["state"], "authenticated")
        self.assertEqual(self.fx.world.opened, [True])  # headless, one browser per run

        second = self.run_and_wait()
        self.assertEqual(second["totals"], {"found": 3, "new": 0})
        self.assertEqual(self.store.list_jobs(score_version="score-v1", run_id=second["id"], only_new=True), [])

    def test_search_url_uses_keywords_and_location(self):
        self.search("backend", location="Jakarta, Indonesia")
        self.run_and_wait()
        self.assertIn("location=Jakarta%2C%20Indonesia", self.collector.calls[0])

    def test_adhoc_and_url_runs(self):
        run = self.run_and_wait(adhoc={"keywords": "data", "location": "Bandung", "posted_within": "week"})
        self.assertEqual(run["trigger"], "adhoc")
        self.assertEqual(run["items"][0]["search_name"], "Ad-hoc: data @ Bandung")
        self.assertIsNone(run["items"][0]["search_id"])
        run = self.run_and_wait(url="https://www.linkedin.com/jobs/search/?keywords=backend&start=50")
        self.assertEqual(run["status"], "completed")
        self.assertNotIn("start=", self.collector.calls[-1])

    def test_inactive_searches_are_not_run_by_default(self):
        self.search("backend")
        self.search("data", active=False)
        run = self.run_and_wait()
        self.assertEqual(len(run["items"]), 1)

    def test_explicit_search_ids(self):
        backend = self.search("backend")
        self.search("data")
        run = self.run_and_wait(search_ids=[backend["id"]])
        self.assertEqual([item["search_id"] for item in run["items"]], [backend["id"]])


class StopRuleTests(RunnerTestCase):
    script = {
        "one": NoJobCardsFound("empty"),
        "two": RuntimeError("boom at /tmp/x"),
        "three": [job("3")],
        "login": LoginRequired("login"),
        "challenge": ChallengeDetected("challenge"),
        "slow": CollectionTimeout([job("9")]),
    }

    def test_one_failure_does_not_stop_the_others(self):
        for keywords in ("one", "two", "three"):
            self.search(keywords)
        run = self.run_and_wait()
        self.assertEqual([item["status"] for item in run["items"]], ["no_results", "failed", "completed"])
        self.assertEqual(run["status"], "partial")
        self.assertIn("boom", run["items"][1]["error"])
        self.assertIn("Two: boom", run["error"])

    def test_needs_login_stops_the_run(self):
        for keywords in ("three", "login", "one"):
            self.search(keywords)
        run = self.run_and_wait()
        self.assertEqual(run["status"], "needs_login")
        self.assertEqual([item["status"] for item in run["items"]], ["completed", "needs_login", "skipped"])
        self.assertEqual(self.store.get_session_state()["state"], "needs_login")

    def test_challenge_stops_the_run(self):
        for keywords in ("challenge", "three"):
            self.search(keywords)
        run = self.run_and_wait()
        self.assertEqual(run["status"], "challenge")
        self.assertEqual([item["status"] for item in run["items"]], ["challenge", "skipped"])

    def test_missing_session_cookie_is_needs_login(self):
        self.fx.world.logged_in = False
        self.search("three")
        run = self.run_and_wait()
        self.assertEqual(run["status"], "needs_login")
        self.assertEqual(self.collector.calls, [])

    def test_timeout_keeps_partial_results(self):
        self.search("slow")
        run = self.run_and_wait()
        self.assertEqual(run["items"][0]["status"], "timeout")
        self.assertEqual(run["items"][0]["found"], 1)
        self.assertEqual(run["status"], "failed")

    def test_all_failed_is_failed(self):
        self.search("two")
        self.assertEqual(self.run_and_wait()["status"], "failed")

    def test_browser_start_failure_fails_the_run(self):
        self.fx.world.open_error = RuntimeError(f"cannot launch {self.fx.config.profile_dir}")
        self.search("three")
        run = self.run_and_wait()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["items"][0]["status"], "skipped")
        self.assertNotIn(str(self.fx.config.profile_dir), run["error"])
        self.assertIn("<redacted>", run["error"])


class AdmissionTests(RunnerTestCase):
    def setUp(self):
        self.release = threading.Event()
        self.started = threading.Event()

        def blocking(limits, should_stop):
            self.started.set()
            while not self.release.wait(0.01):
                if should_stop():
                    return CollectionCancelled("cancelled")
            return [job("1")]

        self.script = {"block": blocking, "fast": [job("2")]}
        super().setUp()
        self.search("block")

    def tearDown(self):
        self.release.set()
        self.runner.wait_idle(5)
        super().tearDown()

    def test_second_run_while_active_is_409(self):
        run = self.runner.start()
        self.assertTrue(self.started.wait(5))
        with self.assertRaises(RunActive) as caught:
            self.runner.start()
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.extra["active_run"], run["id"])
        self.assertEqual(self.services.gate.active_run, run["id"])
        self.release.set()
        self.assertTrue(self.runner.wait_idle(5))
        self.assertIsNone(self.services.gate.active_run)

    def test_cancel_stops_the_running_item(self):
        self.search("fast")
        run = self.runner.start()
        self.assertTrue(self.started.wait(5))
        self.runner.cancel(run["id"])
        self.assertTrue(self.runner.wait_idle(5))
        final = self.store.get_run(run["id"])
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual([item["status"] for item in final["items"]], ["cancelled", "skipped"])
        with self.assertRaises(RunNotActive):
            self.runner.cancel(run["id"])

    def test_login_in_progress_blocks_runs(self):
        self.services.gate.login_active = True
        with self.assertRaises(LoginActive):
            self.runner.start()
        self.services.gate.login_active = False

    def test_too_many_searches_is_rejected(self):
        for index in range(self.fx.config.max_searches_per_run):
            self.search(f"extra{index}")
        with self.assertRaises(InvalidRunRequest):
            self.runner.start()

    def test_invalid_requests(self):
        with self.assertRaises(InvalidRunRequest):
            self.runner.start(search_ids=["missing"])
        with self.assertRaises(InvalidRunRequest):
            self.runner.start(url="https://example.com/jobs/search")
        with self.assertRaises(InvalidRunRequest):
            self.runner.start(adhoc={"keywords": "x"}, url="https://www.linkedin.com/jobs/search/")
        with self.assertRaises(InvalidRunRequest):
            self.runner.start(callback_url="http://evil.test/hook")
        self.assertIsNone(self.store.active_run_id())


class IntervalTests(RunnerTestCase):
    script = {"fast": [job("1")], "login": LoginRequired("x")}
    overrides = {"min_run_interval_minutes": 30}

    def test_min_interval_returns_429_with_retry_after(self):
        self.search("fast")
        self.run_and_wait()
        with self.assertRaises(RunTooSoon) as caught:
            self.runner.start()
        self.assertEqual(caught.exception.status_code, 429)
        self.assertGreater(caught.exception.extra["retry_after_seconds"], 29 * 60)
        later = datetime.now(timezone.utc) + timedelta(minutes=31)
        self.runner._now = lambda: later
        self.runner.start()
        self.assertTrue(self.runner.wait_idle(5))

    def test_needs_login_run_does_not_start_the_clock(self):
        self.search("login")
        self.assertEqual(self.run_and_wait()["status"], "needs_login")
        self.runner.start()
        self.assertTrue(self.runner.wait_idle(5))


class RecoveryTests(RunnerTestCase):
    def test_restart_marks_active_run_interrupted_and_allows_new_run(self):
        self.search("x")
        run_id = self.store.create_run(trigger="api", items=[{"search_url": "u"}])
        self.store.mark_run_started(run_id)
        services = self.fx.restart()
        self.assertEqual(services.store.get_run(run_id)["status"], "interrupted")
        run = services.runner.start()
        self.assertTrue(services.runner.wait_idle(5))
        self.assertNotEqual(services.store.get_run(run["id"])["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
