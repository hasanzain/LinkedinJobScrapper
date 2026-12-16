import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from kerjaradar.browser import (
    BrowserProfileBusy,
    ChallengeDetected,
    LoginRequired,
    ProfileLock,
    assert_authenticated,
)


def page(url):
    mock = Mock(url=url)
    mock.locator.return_value.count.return_value = 0
    return mock


class AssertAuthenticatedTests(unittest.TestCase):
    def test_login_urls_require_manual_login(self):
        for url in (
            "https://www.linkedin.com/login",
            "https://www.linkedin.com/uas/login?session_redirect=x",
            "https://www.linkedin.com/authwall?trk=x",
        ):
            with self.subTest(url=url), self.assertRaises(LoginRequired):
                assert_authenticated(page(url))

    def test_checkpoint_is_a_challenge(self):
        with self.assertRaises(ChallengeDetected):
            assert_authenticated(page("https://www.linkedin.com/checkpoint/challenge/abc"))

    def test_login_form_requires_manual_login(self):
        mock = Mock(url="https://www.linkedin.com/jobs/search/")
        mock.locator.return_value.count.side_effect = [1]
        with self.assertRaises(LoginRequired):
            assert_authenticated(mock)

    def test_search_page_passes(self):
        assert_authenticated(page("https://www.linkedin.com/jobs/search/?keywords=login"))


class ProfileLockTests(unittest.TestCase):
    def test_rejects_live_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "browser-profile"
            first = ProfileLock(profile)
            second = ProfileLock(profile)
            first.acquire()
            try:
                self.assertEqual(first.path.name, ".browser-profile.lock")
                with self.assertRaises(BrowserProfileBusy):
                    second.acquire()
            finally:
                first.release()
            second.acquire()
            second.release()
            self.assertFalse(second.path.exists())

    def test_stale_lock_is_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "browser-profile"
            lock = ProfileLock(profile)
            lock.path.write_text("999999999", encoding="ascii")
            self.assertTrue(lock.remove_if_stale())
            self.assertFalse(lock.path.exists())

    def test_lock_of_this_process_is_not_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = ProfileLock(Path(directory) / "browser-profile")
            lock.path.write_text(str(os.getpid()), encoding="ascii")
            self.assertFalse(lock.remove_if_stale())


if __name__ == "__main__":
    unittest.main()
