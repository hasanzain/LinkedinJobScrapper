"""A single thread that owns every Playwright object.

Playwright's sync API binds its objects to the thread that created them. Runs, session checks
and the headed login browser all execute here, one task at a time, so a login browser opened by
one HTTP request can be closed by another.
"""

from __future__ import annotations

import logging
import queue
import threading
from concurrent.futures import Future
from typing import Any, Callable

log = logging.getLogger("kerjaradar.worker")


class BrowserWorker:
    def __init__(self, idle_interval: float = 2.0, name: str = "browser-worker"):
        self._queue: queue.Queue[tuple[Callable[[], Any], Future] | None] = queue.Queue()
        self._idle_hooks: list[Callable[[], None]] = []
        self._idle_interval = idle_interval
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def add_idle_hook(self, hook: Callable[[], None]) -> None:
        self._idle_hooks.append(hook)

    def submit(self, fn: Callable[[], Any]) -> Future:
        if self._stopped.is_set():
            raise RuntimeError("browser worker is stopped")
        future: Future = Future()
        self._queue.put((fn, future))
        return future

    def call(self, fn: Callable[[], Any], timeout: float | None = None) -> Any:
        return self.submit(fn).result(timeout)

    def stop(self, timeout: float = 30.0, before_exit: Callable[[], None] | None = None) -> None:
        if self._stopped.is_set():
            return
        if before_exit is not None:
            try:
                self.call(before_exit, timeout=timeout)
            except Exception:
                log.exception("cleanup before worker stop failed")
        self._stopped.set()
        self._queue.put(None)
        self._thread.join(timeout)

    def _loop(self) -> None:
        while True:
            try:
                task = self._queue.get(timeout=self._idle_interval)
            except queue.Empty:
                for hook in self._idle_hooks:
                    try:
                        hook()
                    except Exception:
                        log.exception("worker idle hook failed")
                continue
            if task is None:
                return
            fn, future = task
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - delivered to the caller
                future.set_exception(exc)
