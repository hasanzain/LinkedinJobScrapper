import threading
import unittest

from kerjaradar.runner import LoginActive, RunActive
from kerjaradar.session import NoLoginInProgress, ProfileBusy, check_page

from tests.helpers import FakePage, ScriptedCollector, ServicesFixture, job, wait_for


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.release = threading.Event()

        def blocking(limits, should_stop):
            self.release.wait(5)
            return [job("1")]

        self.fx = ServicesFixture(ScriptedCollector({"block": blocking}), login_timeout_minutes=15)
        self.services = self.fx.services
        self.session = self.services.session
        self.world = self.fx.world

    def tearDown(self):
        self.release.set()
        self.services.runner.wait_idle(5)
        self.fx.close()

    def test_check_authenticated(self):
        status = self.session.check()
        self.assertEqual(status["state"], "authenticated")
        self.assertIsNotNone(status["checked_at"])
        self.assertEqual(self.world.opened, [True])

    def test_check_without_cookie_is_needs_login(self):
        self.world.logged_in = False
        self.assertEqual(self.session.check()["state"], "needs_login")

    def test_check_redirected_to_login(self):
        self.world.landing_url = "https://www.linkedin.com/login?session_redirect=feed"
        self.assertEqual(self.session.check()["state"], "needs_login")

    def test_check_challenge(self):
        self.world.landing_url = "https://www.linkedin.com/checkpoint/challenge/x"
        self.assertEqual(self.session.check()["state"], "challenge")

    def test_login_flow_keeps_one_owner(self):
        started = self.session.login_start()
        self.assertEqual(started["state"], "login_in_progress")
        self.assertEqual(started["novnc_url"], "http://10.0.0.5:6080/vnc.html")
        self.assertEqual(self.world.opened, [False])  # headed
        self.assertTrue(self.services.gate.login_active)
        self.assertEqual(self.services.store.get_session_state()["state"], "login_in_progress")
        self.assertEqual(self.session.login_start()["state"], "login_in_progress")  # idempotent
        self.assertEqual(self.world.opened, [False])

        self.services.store.create_search({"name": "b", "keywords": "block"})
        with self.assertRaises(LoginActive):
            self.services.runner.start()
        with self.assertRaises(LoginActive):
            self.session.check()

        finished = self.session.login_finish()
        self.assertEqual(finished["state"], "authenticated")
        self.assertFalse(finished["login_in_progress"])
        self.assertEqual(self.world.opened, [False, True])
        self.assertEqual(self.world.closed, 2)
        with self.assertRaises(NoLoginInProgress):
            self.session.login_finish()

    def test_run_blocks_login_and_check(self):
        self.services.store.create_search({"name": "b", "keywords": "block"})
        self.services.runner.start()
        with self.assertRaises(RunActive):
            self.session.login_start()
        with self.assertRaises(RunActive):
            self.session.check()

    def test_login_times_out(self):
        clock = [0.0]
        self.session._clock = lambda: clock[0]
        self.session.login_start()
        clock[0] = 16 * 60
        self.assertTrue(wait_for(lambda: not self.services.gate.login_active))
        self.assertEqual(self.world.closed, 1)
        self.assertEqual(self.services.store.get_session_state()["state"], "unknown")

    def test_profile_busy_from_another_process(self):
        self.world.busy = True
        with self.assertRaises(ProfileBusy):
            self.session.check()
        self.world.busy = False

    def test_restart_during_login_resets_state(self):
        self.session.login_start()
        services = self.fx.restart()
        self.assertEqual(services.store.get_session_state()["state"], "unknown")
        self.assertFalse(services.gate.login_active)


class CheckPageTests(unittest.TestCase):
    def test_guest_homepage_is_needs_login(self):
        self.assertEqual(check_page(FakePage("https://www.linkedin.com/")), "needs_login")

    def test_feed_is_authenticated(self):
        self.assertEqual(check_page(FakePage("https://www.linkedin.com/feed/")), "authenticated")


if __name__ == "__main__":
    unittest.main()
