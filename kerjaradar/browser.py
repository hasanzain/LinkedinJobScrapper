"""Persistent Chromium profile: one owner at a time, login/challenge detection.

Adapted from jobradar/browser.py. Adds headed mode (login on DISPLAY :99) and a session
cookie check that reads cookie names only, never values.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


class BrowserSessionError(RuntimeError):
    pass


class BrowserProfileBusy(BrowserSessionError):
    pass


class LoginRequired(BrowserSessionError):
    pass


class ChallengeDetected(BrowserSessionError):
    pass


LOGIN_URL_MARKERS = ("/login", "authwall", "/signup", "/uas/")
CHALLENGE_URL_MARKERS = ("/checkpoint", "/challenge")
SESSION_COOKIE = "li_at"


class ProfileLock:
    """Cross-process lock file next to the profile directory, holding the owner's PID."""

    def __init__(self, profile_dir: Path):
        self.profile_dir = Path(profile_dir)
        self.path = self.profile_dir.parent / f".{self.profile_dir.name}.lock"
        self._owned = False

    def acquire(self) -> None:
        self.profile_dir.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(descriptor, str(os.getpid()).encode("ascii"))
                finally:
                    os.close(descriptor)
                self._owned = True
                return
            except FileExistsError:
                if self.remove_if_stale():
                    continue
                raise BrowserProfileBusy("browser profile is already in use")
        raise BrowserProfileBusy("browser profile lock could not be acquired")

    def remove_if_stale(self) -> bool:
        """Remove the lock if its owner process no longer exists. Returns True if no lock remains."""
        try:
            pid = int(self.path.read_text(encoding="ascii").strip())
        except FileNotFoundError:
            return True
        except (ValueError, OSError):
            pid = None
        if pid is not None and _process_alive(pid):
            return False
        try:
            self.path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def release(self) -> None:
        if not self._owned:
            return
        self._owned = False
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _process_alive(pid: int) -> bool:
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def assert_authenticated(page: Any) -> None:
    url = (page.url or "").casefold()
    if any(marker in url for marker in CHALLENGE_URL_MARKERS):
        raise ChallengeDetected("LinkedIn requires a verification step")
    if any(marker in url for marker in LOGIN_URL_MARKERS):
        raise LoginRequired("LinkedIn session requires manual login")
    if page.locator('input[name="session_key"], input[name="session_password"]').count():
        raise LoginRequired("LinkedIn session requires manual login")
    if page.locator('[data-test-id*="challenge"], [class*="challenge"], [id*="challenge"]').count():
        raise ChallengeDetected("LinkedIn requires a verification step")


class BrowserSession:
    def __init__(self, profile_dir: str | Path, headless: bool = True, viewport: tuple[int, int] | None = None):
        self.profile_dir = Path(profile_dir)
        self.headless = headless
        self.viewport = viewport
        self._playwright: Any = None
        self.context: Any = None
        self._lock = ProfileLock(self.profile_dir)

    def start(self) -> "BrowserSession":
        from playwright.sync_api import sync_playwright

        self._lock.acquire()
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self._playwright = sync_playwright().start()
            options: dict[str, Any] = {"headless": self.headless}
            if self.viewport:
                options["viewport"] = {"width": self.viewport[0], "height": self.viewport[1]}
            elif not self.headless:
                options["no_viewport"] = True
            self.context = self._playwright.chromium.launch_persistent_context(str(self.profile_dir), **options)
            return self
        except BaseException:
            self.close()
            raise

    def new_page(self) -> Any:
        if self.context is None:
            raise RuntimeError("BrowserSession has not started")
        return self.context.new_page()

    def first_page(self) -> Any:
        if self.context is None:
            raise RuntimeError("BrowserSession has not started")
        return self.context.pages[0] if self.context.pages else self.context.new_page()

    def has_linkedin_session(self) -> bool:
        """True if the profile holds a LinkedIn session cookie. Only cookie names are read."""
        if self.context is None:
            return False
        cookies = self.context.cookies("https://www.linkedin.com")
        return any(cookie.get("name") == SESSION_COOKIE for cookie in cookies)

    def close(self) -> None:
        try:
            if self.context is not None:
                try:
                    self.context.close()
                finally:
                    self.context = None
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                finally:
                    self._playwright = None
        finally:
            self._lock.release()

    def __enter__(self) -> "BrowserSession":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()
