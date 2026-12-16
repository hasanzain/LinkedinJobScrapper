"""Configuration from environment variables (docs/SPEC.md §9)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

HARD_MAX_RESULTS = 10
LINKEDIN_LOGIN_URL = "https://www.linkedin.com/login"
LINKEDIN_FEED_URL = "https://www.linkedin.com/feed/"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    api_key: str
    data_dir: Path = Path("/data")
    app_version: str = "dev"
    public_novnc_url: str = ""
    callback_allowed_hosts: frozenset[str] = field(default_factory=frozenset)
    max_results: int = HARD_MAX_RESULTS
    max_detail_pages: int = 5
    search_timeout_seconds: float = 180.0
    max_searches_per_run: int = 10
    min_run_interval_minutes: float = 30.0
    login_timeout_minutes: float = 15.0
    page_timeout_ms: int = 30_000
    callback_retry_delays: tuple[float, ...] = (2.0, 5.0, 15.0)
    callback_timeout_seconds: float = 10.0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kerjaradar.sqlite3"

    @property
    def profile_dir(self) -> Path:
        return self.data_dir / "browser-profile"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, require_api_key: bool = True) -> "Config":
        env = os.environ if env is None else env
        api_key = env.get("API_KEY", "").strip()
        if require_api_key and not api_key:
            raise ConfigError("API_KEY wajib diisi")
        bind_ip = env.get("BIND_IP", "").strip()
        novnc = env.get("PUBLIC_NOVNC_URL", "").strip()
        if not novnc and bind_ip and bind_ip != "0.0.0.0":
            novnc = f"http://{bind_ip}:6080/vnc.html"
        hosts = frozenset(
            host.strip().lower() for host in env.get("CALLBACK_ALLOWED_HOSTS", "").split(",") if host.strip()
        )
        return cls(
            api_key=api_key,
            data_dir=Path(env.get("DATA_DIR", "/data") or "/data"),
            app_version=env.get("APP_VERSION", "dev").strip() or "dev",
            public_novnc_url=novnc,
            callback_allowed_hosts=hosts,
            max_results=min(_int(env, "MAX_RESULTS", HARD_MAX_RESULTS, 1), HARD_MAX_RESULTS),
            max_detail_pages=_int(env, "MAX_DETAIL_PAGES", 5, 0),
            search_timeout_seconds=float(_int(env, "SEARCH_TIMEOUT_SECONDS", 180, 10)),
            max_searches_per_run=_int(env, "MAX_SEARCHES_PER_RUN", 10, 1),
            min_run_interval_minutes=float(_int(env, "MIN_RUN_INTERVAL_MINUTES", 30, 0)),
            login_timeout_minutes=float(_int(env, "LOGIN_TIMEOUT_MINUTES", 15, 1)),
        )


def _int(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} harus bilangan bulat") from exc
    if value < minimum:
        raise ConfigError(f"{name} minimal {minimum}")
    return value
