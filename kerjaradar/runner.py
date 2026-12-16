"""Serial run execution (docs/SPEC.md §5, §6.4, §8).

One run at a time. `needs_login` and `challenge` stop the run; any other error only ends that
item. Status is persisted at every step so a restart can recover.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, ContextManager, Iterable, Protocol, Sequence

from .browser import BrowserProfileBusy, ChallengeDetected, LoginRequired
from .callbacks import CallbackSender
from .collector import (
    CollectionCancelled,
    CollectionLimits,
    CollectionTimeout,
    Collector,
    JobCardSchemaMismatch,
    NoJobCardsFound,
)
from .config import HARD_MAX_RESULTS, Config
from .scoring import Job, Preferences, score_job
from .store import NotFound, Store
from .urls import url_for_search, build_search_url, validate_search_url
from .worker import BrowserWorker

log = logging.getLogger("kerjaradar.runner")

STOP_STATUSES = ("needs_login", "challenge", "cancelled")
OK_ITEM_STATUSES = ("completed", "no_results")
BAD_ITEM_STATUSES = ("failed", "timeout")
# Runs that never collected anything do not start the minimum-interval clock.
INTERVAL_IGNORED_STATUSES = ("needs_login", "challenge", "interrupted")


class RunError(Exception):
    status_code = 400
    code = "run_error"

    def __init__(self, message: str, **extra: Any):
        super().__init__(message)
        self.message = message
        self.extra = extra


class InvalidRunRequest(RunError):
    status_code = 422
    code = "invalid_run_request"


class RunActive(RunError):
    status_code = 409
    code = "run_active"


class LoginActive(RunError):
    status_code = 409
    code = "login_in_progress"


class RunTooSoon(RunError):
    status_code = 429
    code = "run_too_soon"


class RunNotActive(RunError):
    status_code = 409
    code = "run_not_active"


class BrowserLike(Protocol):
    def new_page(self) -> Any: ...

    def has_linkedin_session(self) -> bool: ...


BrowserFactory = Callable[[bool], ContextManager[BrowserLike]]
CollectorFactory = Callable[[CollectionLimits, Callable[[], bool]], Any]


def default_collector_factory(limits: CollectionLimits, should_stop: Callable[[], bool]) -> Collector:
    return Collector(limits, should_stop)


@dataclass
class Gate:
    """In-process ownership of the browser profile: one active run or one login, never both."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    active_run: str | None = None
    login_active: bool = False


def sanitize_error(error: BaseException | str, secrets: Iterable[str] = ()) -> str:
    text = str(error) if not isinstance(error, str) else error
    first = next((line.strip() for line in text.splitlines() if line.strip()), "") or type(error).__name__
    for secret in secrets:
        if secret:
            first = first.replace(secret, "<redacted>")
    return first[:300]


class Runner:
    def __init__(
        self,
        config: Config,
        store: Store,
        worker: BrowserWorker,
        gate: Gate,
        browser_factory: BrowserFactory,
        *,
        collector_factory: CollectorFactory = default_collector_factory,
        callbacks: CallbackSender | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.config = config
        self.store = store
        self.worker = worker
        self.gate = gate
        self.browser_factory = browser_factory
        self.collector_factory = collector_factory
        self.callbacks = callbacks
        self._now = now
        self._cancel: dict[str, threading.Event] = {}
        self._idle = threading.Event()
        self._idle.set()
        self._secrets = (str(config.profile_dir), str(config.data_dir))

    # ------------------------------------------------------------------ planning

    def plan_items(
        self,
        *,
        search_ids: Sequence[str] | None = None,
        adhoc: dict[str, Any] | None = None,
        url: str | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Resolve a run request into (trigger, items). Raises InvalidRunRequest."""
        sources = sum(value is not None for value in (search_ids, adhoc, url))
        if sources > 1:
            raise InvalidRunRequest("choose one source: search_ids, adhoc or url")
        if adhoc is not None:
            try:
                search_url = build_search_url(
                    adhoc["keywords"],
                    adhoc.get("location", ""),
                    geo_id=adhoc.get("geo_id"),
                    posted_within=adhoc.get("posted_within", "day"),
                    work_modes=adhoc.get("work_modes") or (),
                    experience_levels=adhoc.get("experience_levels") or (),
                )
            except (KeyError, ValueError) as exc:
                raise InvalidRunRequest(str(exc)) from exc
            label = f"Ad-hoc: {adhoc['keywords']}" + (f" @ {adhoc['location']}" if adhoc.get("location") else "")
            return "adhoc", [
                {"search_id": None, "label": label, "search_url": search_url,
                 "max_results": self._max_results(adhoc.get("max_results")), "preferences": {}}
            ]
        if url is not None:
            try:
                search_url = validate_search_url(url)
            except ValueError as exc:
                raise InvalidRunRequest(str(exc)) from exc
            return "adhoc", [
                {"search_id": None, "label": "Ad-hoc: LinkedIn URL", "search_url": search_url,
                 "max_results": self._max_results(None), "preferences": {}}
            ]
        if search_ids is not None:
            if not search_ids:
                raise InvalidRunRequest("search_ids is empty")
            searches = []
            for search_id in dict.fromkeys(search_ids):
                try:
                    searches.append(self.store.get_search(search_id))
                except NotFound as exc:
                    raise InvalidRunRequest(f"unknown search id: {search_id}") from exc
        else:
            searches = self.store.list_searches(active=True)
            if not searches:
                raise InvalidRunRequest("there are no active searches")
        if len(searches) > self.config.max_searches_per_run:
            raise InvalidRunRequest(
                f"a run may contain at most {self.config.max_searches_per_run} searches (got {len(searches)})"
            )
        return "api", [
            {
                "search_id": search["id"],
                "label": search["name"],
                "search_url": url_for_search(search),
                "max_results": self._max_results(search["max_results"]),
                "preferences": search["preferences"],
            }
            for search in searches
        ]

    def _max_results(self, requested: int | None) -> int:
        cap = min(self.config.max_results, HARD_MAX_RESULTS)
        return max(1, min(requested or cap, cap))

    # ------------------------------------------------------------------ admission

    def start(
        self,
        *,
        search_ids: Sequence[str] | None = None,
        adhoc: dict[str, Any] | None = None,
        url: str | None = None,
        callback_url: str | None = None,
    ) -> dict[str, Any]:
        trigger, items = self.plan_items(search_ids=search_ids, adhoc=adhoc, url=url)
        if callback_url is not None:
            if self.callbacks is None:
                raise InvalidRunRequest("callbacks are not configured")
            try:
                callback_url = self.callbacks.validate(callback_url)
            except ValueError as exc:
                raise InvalidRunRequest(str(exc)) from exc
        with self.gate.lock:
            active = self.gate.active_run or self.store.active_run_id()
            if active:
                raise RunActive("another run is still active", active_run=active)
            if self.gate.login_active:
                raise LoginActive("a manual LinkedIn login is in progress; call /api/session/login/finish first")
            self._check_interval()
            run_id = self.store.create_run(trigger=trigger, items=items, callback_url=callback_url)
            self.gate.active_run = run_id
            self._cancel[run_id] = threading.Event()
            self._idle.clear()
        try:
            self.worker.submit(lambda: self._execute(run_id))
        except BaseException:
            self._finish_unstarted(run_id, "browser worker is not running")
            raise
        return self.store.get_run(run_id)

    def _check_interval(self) -> None:
        minutes = self.config.min_run_interval_minutes
        if minutes <= 0:
            return
        last = self.store.last_run_started_at(INTERVAL_IGNORED_STATUSES)
        if not last:
            return
        last_dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
        ready_at = last_dt + timedelta(minutes=minutes)
        now = self._now()
        if now < ready_at:
            wait = int((ready_at - now).total_seconds()) + 1
            raise RunTooSoon(
                f"the previous run started less than {minutes:g} minutes ago",
                retry_after_seconds=wait,
            )

    def cancel(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run["status"] not in ("queued", "running"):
            raise RunNotActive(f"run {run_id} is {run['status']}")
        event = self._cancel.get(run_id)
        if event is None:
            raise RunNotActive(f"run {run_id} is not owned by this process")
        event.set()
        return self.store.get_run(run_id)

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Test helper: wait until no run is active."""
        return self._idle.wait(timeout)

    # ------------------------------------------------------------------ execution (worker thread)

    def _execute(self, run_id: str) -> None:
        cancel = self._cancel.get(run_id) or threading.Event()
        stop_status: str | None = None
        run_error: str | None = None
        try:
            self.store.mark_run_started(run_id)
            items = self.store.run_items(run_id)
            if cancel.is_set():
                stop_status = "cancelled"
            else:
                log.info("run %s started with %d search(es)", run_id, len(items))
                with self.browser_factory(True) as browser:
                    for item in items:
                        if cancel.is_set():
                            stop_status = "cancelled"
                            break
                        status = self._execute_item(browser, run_id, item, cancel)
                        if status in STOP_STATUSES:
                            stop_status = status
                            break
        except BrowserProfileBusy:
            run_error = "browser profile is in use (manual login or another process)"
        except Exception as exc:  # noqa: BLE001 - recorded on the run
            run_error = f"browser error: {sanitize_error(exc, self._secrets)}"
            log.error("run %s failed: %s", run_id, run_error)  # sanitized: no profile paths in logs
        finally:
            self._finalize(run_id, stop_status, run_error)

    def _execute_item(self, browser: BrowserLike, run_id: str, item: dict[str, Any], cancel: threading.Event) -> str:
        item_id = item["id"]
        self.store.mark_item_started(item_id)
        limits = CollectionLimits(
            max_rows=item["max_results"],
            max_detail_pages=self.config.max_detail_pages,
            timeout_seconds=self.config.search_timeout_seconds,
            page_timeout_ms=self.config.page_timeout_ms,
        )
        preferences = Preferences.from_mapping(item["preferences"])

        def score(job: Job):
            return score_job(job, preferences)

        page = None
        try:
            if not browser.has_linkedin_session():
                raise LoginRequired("browser profile has no LinkedIn session")
            page = browser.new_page()
            collector = self.collector_factory(limits, cancel.is_set)
            jobs = collector.collect(page, item["search_url"])
            found, new = self.store.record_item_results(
                run_id=run_id, item_id=item_id, search_id=item["search_id"], jobs=jobs, score=score
            )
            self.store.set_session_state("authenticated")
            log.info("run %s item %s completed: %d found, %d new", run_id, item_id, found, new)
            return "completed"
        except NoJobCardsFound:
            self.store.finish_item(item_id, "no_results")
            self.store.set_session_state("authenticated")
            return "no_results"
        except LoginRequired as exc:
            self.store.finish_item(item_id, "needs_login", sanitize_error(exc, self._secrets))
            self.store.set_session_state("needs_login", "detected during a run")
            return "needs_login"
        except ChallengeDetected as exc:
            self.store.finish_item(item_id, "challenge", sanitize_error(exc, self._secrets))
            self.store.set_session_state("challenge", "detected during a run")
            return "challenge"
        except CollectionCancelled:
            self.store.finish_item(item_id, "cancelled", "run was cancelled")
            return "cancelled"
        except CollectionTimeout as exc:
            self.store.record_item_results(
                run_id=run_id, item_id=item_id, search_id=item["search_id"], jobs=exc.jobs, score=score,
                status="timeout", error=f"search time limit of {self.config.search_timeout_seconds:g}s exceeded",
            )
            return "timeout"
        except JobCardSchemaMismatch as exc:
            self.store.finish_item(item_id, "failed", sanitize_error(exc))
            return "failed"
        except Exception as exc:  # noqa: BLE001 - one failing search must not stop the others
            if type(exc).__name__ == "TimeoutError":  # playwright.sync_api.TimeoutError
                self.store.finish_item(item_id, "timeout", sanitize_error(exc, self._secrets))
                return "timeout"
            message = sanitize_error(exc, self._secrets)
            log.warning("run %s item %s failed: %s", run_id, item_id, message)
            self.store.finish_item(item_id, "failed", message)
            return "failed"
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:  # noqa: BLE001
                    pass

    def _finalize(self, run_id: str, stop_status: str | None, run_error: str | None) -> None:
        try:
            self.store.skip_pending_items(run_id)
            items = self.store.run_items(run_id)
            status = self._final_status(items, stop_status, run_error)
            if run_error is None and status in ("failed", "partial", "needs_login", "challenge"):
                errors = [f"{item['search_name']}: {item['error']}" for item in items if item["error"]]
                run_error = "; ".join(errors)[:500] or None
            self.store.finish_run(run_id, status, run_error)
            log.info("run %s finished: %s", run_id, status)
        except Exception:  # noqa: BLE001
            log.exception("could not finalize run %s", run_id)
            self.store.finish_run(run_id, "failed", "internal error while finishing the run")
        finally:
            with self.gate.lock:
                if self.gate.active_run == run_id:
                    self.gate.active_run = None
                self._cancel.pop(run_id, None)
                self._idle.set()
        self._send_callback(run_id)

    @staticmethod
    def _final_status(items: list[dict[str, Any]], stop_status: str | None, run_error: str | None) -> str:
        if stop_status:
            return stop_status
        ok = sum(item["status"] in OK_ITEM_STATUSES for item in items)
        bad = sum(item["status"] in BAD_ITEM_STATUSES for item in items)
        if run_error and ok == 0:
            return "failed"
        if bad == 0 and ok > 0:
            return "completed"
        if ok > 0:
            return "partial"
        return "failed"

    def _finish_unstarted(self, run_id: str, error: str) -> None:
        self.store.skip_pending_items(run_id)
        self.store.finish_run(run_id, "failed", error)
        with self.gate.lock:
            if self.gate.active_run == run_id:
                self.gate.active_run = None
            self._cancel.pop(run_id, None)
            self._idle.set()

    def _send_callback(self, run_id: str) -> None:
        url = self.store.run_callback_url(run_id)
        if url and self.callbacks is not None:
            self.callbacks.send_async(run_id, url)

    # ------------------------------------------------------------------ startup

    def recover(self) -> list[str]:
        """Mark runs left active by a previous process as interrupted and notify their callbacks."""
        recovered = self.store.recover_interrupted()
        for run in recovered:
            log.warning("run %s marked interrupted after restart", run["id"])
            if run["callback_url"] and self.callbacks is not None:
                self.callbacks.send_async(run["id"], run["callback_url"])
        return [run["id"] for run in recovered]


def run_payload(store: Store, run_id: str) -> dict[str, Any]:
    payload = store.get_run(run_id)
    payload["event"] = "run.finished"
    payload["jobs_url"] = f"/api/jobs?run_id={run_id}&only_new=true"
    return payload
