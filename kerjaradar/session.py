"""LinkedIn session: headless check, manual login in a headed browser on Xvfb (docs/SPEC.md §6.2)."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

from .browser import BrowserProfileBusy, ChallengeDetected, LoginRequired, assert_authenticated
from .config import LINKEDIN_FEED_URL, LINKEDIN_LOGIN_URL, Config
from .runner import BrowserFactory, Gate, LoginActive, RunActive, RunError, sanitize_error
from .store import Store
from .worker import BrowserWorker

log = logging.getLogger("kerjaradar.session")

CHECK_TIMEOUT_SECONDS = 120.0


class ProfileBusy(RunError):
    status_code = 409
    code = "profile_busy"


class NoLoginInProgress(RunError):
    status_code = 409
    code = "no_login_in_progress"


class SessionUnavailable(RunError):
    status_code = 503
    code = "browser_unavailable"


def check_page(page: Any, *, feed_url: str = LINKEDIN_FEED_URL, timeout_ms: int = 30_000) -> str:
    """Open the feed and classify the session. Returns authenticated, needs_login or challenge."""
    page.goto(feed_url, wait_until="domcontentloaded", timeout=timeout_ms)
    page.wait_for_timeout(1_500)
    try:
        assert_authenticated(page)
    except ChallengeDetected:
        return "challenge"
    except LoginRequired:
        return "needs_login"
    # Logged-out visitors are redirected away from the feed (login page, authwall or the guest homepage).
    if not urlsplit(page.url or "").path.startswith("/feed"):
        return "needs_login"
    return "authenticated"


class SessionManager:
    def __init__(
        self,
        config: Config,
        store: Store,
        worker: BrowserWorker,
        gate: Gate,
        browser_factory: BrowserFactory,
        *,
        clock: Callable[[], float] = time.monotonic,
        feed_url: str = LINKEDIN_FEED_URL,
        login_url: str = LINKEDIN_LOGIN_URL,
    ):
        self.config = config
        self.store = store
        self.worker = worker
        self.gate = gate
        self.browser_factory = browser_factory
        self._clock = clock
        self._feed_url = feed_url
        self._login_url = login_url
        self._login_context: Any = None  # owned by the worker thread
        self._login_deadline: float | None = None
        self._login_expires_at: str | None = None
        self._secrets = (str(config.profile_dir), str(config.data_dir))
        worker.add_idle_hook(self._expire_login)

    # ------------------------------------------------------------------ public API

    def status(self) -> dict[str, Any]:
        state = self.store.get_session_state()
        state["login_in_progress"] = self.gate.login_active
        if self.gate.login_active:
            state["login_expires_at"] = self._login_expires_at
            state["novnc_url"] = self.config.public_novnc_url or None
        return state

    def recover(self) -> None:
        if self.store.get_session_state()["state"] == "login_in_progress":
            self.store.set_session_state("unknown", "service restarted during a manual login", checked=False)

    def check(self) -> dict[str, Any]:
        with self.gate.lock:
            if self.gate.active_run:
                raise RunActive("a run is active", active_run=self.gate.active_run)
            if self.gate.login_active:
                raise LoginActive("a manual login is in progress; call /api/session/login/finish")
        self._call(self._check_in_worker)
        return self.status()

    def login_start(self) -> dict[str, Any]:
        with self.gate.lock:
            if self.gate.active_run:
                raise RunActive("a run is active", active_run=self.gate.active_run)
            if self.gate.login_active:
                return self._login_response()
            self.gate.login_active = True
        try:
            self._call(self._open_login_in_worker)
        except BaseException:
            with self.gate.lock:
                self.gate.login_active = False
            raise
        return self._login_response()

    def login_finish(self) -> dict[str, Any]:
        with self.gate.lock:
            if not self.gate.login_active:
                raise NoLoginInProgress("no manual login is in progress; call /api/session/login/start first")
        try:
            self._call(self._finish_login_in_worker)
        finally:
            with self.gate.lock:
                self.gate.login_active = False
        return self.status()

    def shutdown_in_worker(self) -> None:
        """Close an open login browser. Must run on the worker thread."""
        self._close_login()

    # ------------------------------------------------------------------ worker-thread functions

    def _call(self, fn: Callable[[], Any]) -> Any:
        try:
            return self.worker.call(fn, timeout=CHECK_TIMEOUT_SECONDS)
        except BrowserProfileBusy as exc:
            raise ProfileBusy("browser profile is in use by another process (CLI login?)") from exc
        except RunError:
            raise
        except TimeoutError as exc:
            raise SessionUnavailable("the browser did not respond in time") from exc
        except Exception as exc:  # noqa: BLE001
            message = sanitize_error(exc, self._secrets)
            log.warning("session operation failed: %s", message)
            raise SessionUnavailable(f"browser error: {message}") from exc

    def _check_in_worker(self) -> str:
        with self.browser_factory(True) as browser:
            if not browser.has_linkedin_session():
                state = "needs_login"
            else:
                page = browser.new_page()
                try:
                    state = check_page(page, feed_url=self._feed_url, timeout_ms=self.config.page_timeout_ms)
                finally:
                    page.close()
        detail = {
            "authenticated": None,
            "needs_login": "LinkedIn session is missing or expired",
            "challenge": "LinkedIn requires a verification step; finish it via noVNC",
        }[state]
        self.store.set_session_state(state, detail)
        log.info("session check: %s", state)
        return state

    def _open_login_in_worker(self) -> None:
        self._close_login()
        context = self.browser_factory(False)
        browser = context.__enter__()
        try:
            page = browser.first_page() if hasattr(browser, "first_page") else browser.new_page()
            page.goto(self._login_url, wait_until="domcontentloaded", timeout=self.config.page_timeout_ms)
        except BaseException:
            context.__exit__(None, None, None)
            raise
        self._login_context = context
        minutes = self.config.login_timeout_minutes
        self._login_deadline = self._clock() + minutes * 60
        self._login_expires_at = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        self.store.set_session_state("login_in_progress", "waiting for manual login via noVNC", checked=False)
        log.info("manual login browser opened")

    def _finish_login_in_worker(self) -> str:
        self._close_login()
        return self._check_in_worker()

    def _close_login(self) -> None:
        context, self._login_context = self._login_context, None
        self._login_deadline = None
        self._login_expires_at = None
        if context is not None:
            try:
                context.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                log.warning("closing the login browser failed")

    def _expire_login(self) -> None:
        if self._login_deadline is None or self._clock() < self._login_deadline:
            return
        log.warning("manual login timed out; closing the login browser")
        self._close_login()
        self.store.set_session_state("unknown", "manual login timed out; run /api/session/check")
        with self.gate.lock:
            self.gate.login_active = False

    def _login_response(self) -> dict[str, Any]:
        return {
            "state": "login_in_progress",
            "novnc_url": self.config.public_novnc_url or None,
            "login_expires_at": self._login_expires_at,
            "next": "Login in the Chromium window via noVNC, then call POST /api/session/login/finish",
        }
