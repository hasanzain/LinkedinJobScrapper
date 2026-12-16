"""Run-finished callbacks: allowlisted hosts only, no redirects, retry with backoff (docs/SPEC.md §6.6)."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

log = logging.getLogger("kerjaradar.callbacks")


class CallbackNotAllowed(ValueError):
    pass


def validate_callback_url(url: str, allowed_hosts: Iterable[str]) -> str:
    allowed = {host.lower() for host in allowed_hosts}
    try:
        parts = urlsplit((url or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        raise CallbackNotAllowed("callback_url is not a valid URL") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise CallbackNotAllowed("callback_url must be an http(s) URL")
    if parts.username or parts.password:
        raise CallbackNotAllowed("callback_url must not contain credentials")
    if not allowed:
        raise CallbackNotAllowed("callbacks are disabled: CALLBACK_ALLOWED_HOSTS is empty")
    if host not in allowed:
        raise CallbackNotAllowed(f"callback host {host} is not in CALLBACK_ALLOWED_HOSTS")
    return url.strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, ANN001
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class CallbackSender:
    def __init__(
        self,
        allowed_hosts: Iterable[str],
        payload_for: Callable[[str], dict[str, Any]],
        record: Callable[[str, str, int, str | None], None],
        *,
        retry_delays: Iterable[float] = (2.0, 5.0, 15.0),
        timeout: float = 10.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.allowed_hosts = frozenset(host.lower() for host in allowed_hosts)
        self._payload_for = payload_for
        self._record = record
        self._retry_delays = tuple(retry_delays)
        self._timeout = timeout
        self._sleep = sleep

    def validate(self, url: str) -> str:
        return validate_callback_url(url, self.allowed_hosts)

    def send_async(self, run_id: str, url: str) -> threading.Thread:
        thread = threading.Thread(target=self.send, args=(run_id, url), name=f"callback-{run_id[:8]}", daemon=True)
        thread.start()
        return thread

    def send(self, run_id: str, url: str) -> bool:
        """POST the run summary. Initial attempt plus one retry per configured delay."""
        try:
            self.validate(url)
        except CallbackNotAllowed as exc:
            self._record(run_id, "rejected", 0, str(exc))
            return False
        body = json.dumps(self._payload_for(run_id)).encode("utf-8")
        attempts = 0
        error: str | None = None
        for delay in (0.0, *self._retry_delays):
            if delay:
                self._sleep(delay)
            attempts += 1
            request = urllib.request.Request(
                url, data=body, method="POST", headers={"Content-Type": "application/json"}
            )
            try:
                with _OPENER.open(request, timeout=self._timeout) as response:
                    status = response.status
                if 200 <= status < 300:
                    self._record(run_id, "delivered", attempts, None)
                    return True
                error = f"HTTP {status}"
            except urllib.error.HTTPError as exc:
                error = f"HTTP {exc.code}"
            except (urllib.error.URLError, OSError) as exc:
                error = type(exc).__name__ if not getattr(exc, "reason", None) else f"{type(exc).__name__}: {exc.reason}"
            log.warning("callback for run %s failed (attempt %d): %s", run_id, attempts, error)
        self._record(run_id, "failed", attempts, error)
        return False
