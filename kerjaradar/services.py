"""Wiring: one store, one browser worker, one gate, shared by the API and the runner."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from .browser import BrowserSession, ProfileLock
from .callbacks import CallbackSender
from .config import Config
from .runner import BrowserFactory, CollectorFactory, Gate, Runner, default_collector_factory, run_payload
from .session import SessionManager
from .store import Store
from .worker import BrowserWorker

log = logging.getLogger("kerjaradar")


@dataclass
class Services:
    config: Config
    store: Store
    worker: BrowserWorker
    gate: Gate
    runner: Runner
    session: SessionManager

    def close(self) -> None:
        self.worker.stop(before_exit=self.session.shutdown_in_worker)
        self.store.close()


def chromium_factory(config: Config) -> BrowserFactory:
    @contextmanager
    def factory(headless: bool) -> Iterator[BrowserSession]:
        session = BrowserSession(config.profile_dir, headless=headless)
        session.start()
        try:
            yield session
        finally:
            session.close()

    return factory


def build_services(
    config: Config,
    *,
    browser_factory: BrowserFactory | None = None,
    collector_factory: CollectorFactory = default_collector_factory,
    worker_idle_interval: float = 2.0,
    recover: bool = True,
) -> Services:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(config.db_path)
    worker = BrowserWorker(idle_interval=worker_idle_interval)
    gate = Gate()
    factory = browser_factory or chromium_factory(config)
    callbacks = CallbackSender(
        config.callback_allowed_hosts,
        lambda run_id: run_payload(store, run_id),
        store.set_callback_result,
        retry_delays=config.callback_retry_delays,
        timeout=config.callback_timeout_seconds,
    )
    runner = Runner(config, store, worker, gate, factory, collector_factory=collector_factory, callbacks=callbacks)
    session = SessionManager(config, store, worker, gate, factory)
    if recover:
        ProfileLock(config.profile_dir).remove_if_stale()
        runner.recover()
        session.recover()
    return Services(config, store, worker, gate, runner, session)
