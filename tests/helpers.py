"""Fakes shared by runner, session and API tests. No Chromium needed."""

from __future__ import annotations

import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from kerjaradar.config import Config
from kerjaradar.scoring import Job
from kerjaradar.services import Services, build_services

FIXTURES = Path(__file__).parent / "fixtures"


def job(job_id: str, title: str = "Backend Engineer", company: str = "PT Contoh", **extra: Any) -> Job:
    return Job(
        title=title,
        company=company,
        location=extra.pop("location", "Jakarta"),
        work_mode=extra.pop("work_mode", "Hybrid"),
        description=extra.pop("description", "Python SQL Docker"),
        canonical_url=f"https://www.linkedin.com/jobs/view/{job_id}/",
        stable_job_id=job_id,
        **extra,
    )


class FakePage:
    def __init__(self, url: str = "https://www.linkedin.com/feed/"):
        self.url = url
        self.closed = False
        self.visited: list[str] = []

    def goto(self, url: str, **_: Any) -> None:
        self.visited.append(url)

    def wait_for_timeout(self, _: int) -> None:
        pass

    def locator(self, _: str) -> "FakeLocator":
        return FakeLocator()

    def close(self) -> None:
        self.closed = True


class FakeLocator:
    def count(self) -> int:
        return 0


class FakeBrowser:
    def __init__(self, world: "FakeWorld", headless: bool):
        self.world = world
        self.headless = headless

    def has_linkedin_session(self) -> bool:
        return self.world.logged_in

    def new_page(self) -> FakePage:
        page = FakePage(self.world.landing_url)
        self.world.pages.append(page)
        return page

    def first_page(self) -> FakePage:
        return self.new_page()


class FakeWorld:
    """State of the fake browser profile."""

    def __init__(self) -> None:
        self.logged_in = True
        self.landing_url = "https://www.linkedin.com/feed/"
        self.pages: list[FakePage] = []
        self.opened: list[bool] = []  # headless flag per open
        self.closed = 0
        self.open_error: BaseException | None = None
        self.lock = threading.Lock()
        self.busy = False

    def factory(self, headless: bool):
        @contextmanager
        def manager() -> Iterator[FakeBrowser]:
            if self.open_error is not None:
                raise self.open_error
            with self.lock:
                if self.busy:
                    from kerjaradar.browser import BrowserProfileBusy

                    raise BrowserProfileBusy("busy")
                self.busy = True
            self.opened.append(headless)
            try:
                yield FakeBrowser(self, headless)
            finally:
                with self.lock:
                    self.busy = False
                self.closed += 1

        return manager()


class ScriptedCollector:
    """Returns or raises per search URL. `script[url]` is a list of jobs, an exception, or a callable."""

    def __init__(self, script: dict[str, Any], default: Any = ()):
        self.script = script
        self.default = default
        self.calls: list[str] = []

    def factory(self, limits, should_stop):
        collector = self

        class _Collector:
            def collect(self, page, url):
                collector.calls.append(url)
                outcome = collector.script.get(_key(url), collector.default)
                if callable(outcome) and not isinstance(outcome, type):
                    outcome = outcome(limits, should_stop)
                if isinstance(outcome, BaseException):
                    raise outcome
                return list(outcome)[: limits.max_rows]

        return _Collector()


def _key(url: str) -> str:
    from urllib.parse import parse_qs, urlsplit

    query = parse_qs(urlsplit(url).query)
    return query.get("keywords", [url])[0]


def make_config(directory: str | Path, **overrides: Any) -> Config:
    values: dict[str, Any] = {
        "api_key": "test-key",
        "data_dir": Path(directory),
        "app_version": "abc1234",
        "public_novnc_url": "http://10.0.0.5:6080/vnc.html",
        "callback_allowed_hosts": frozenset({"127.0.0.1"}),
        "min_run_interval_minutes": 0,
        "callback_retry_delays": (0.01, 0.01, 0.01),
        "callback_timeout_seconds": 2.0,
    }
    values.update(overrides)
    return Config(**values)


class ServicesFixture:
    def __init__(self, collector: ScriptedCollector | None = None, **config_overrides: Any):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.world = FakeWorld()
        self.collector = collector or ScriptedCollector({})
        self.config = make_config(self.dir, **config_overrides)
        self.services = self._build()

    def _build(self, recover: bool = True) -> Services:
        return build_services(
            self.config,
            browser_factory=self.world.factory,
            collector_factory=self.collector.factory,
            worker_idle_interval=0.05,
            recover=recover,
        )

    def restart(self) -> Services:
        """Simulate a container restart: abandon the worker, reopen the database and recover."""
        self.services.worker.stop(timeout=1)
        self.services.store.close()
        self.services = self._build()
        return self.services

    def close(self) -> None:
        try:
            self.services.close()
        finally:
            self._tmp.cleanup()


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()
