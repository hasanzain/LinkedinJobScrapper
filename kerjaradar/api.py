"""HTTP API for n8n (docs/SPEC.md §6). Every /api route requires X-API-Key; /health does not."""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from typing import Annotated, Any, AsyncIterator

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .config import Config
from .models import RunCreate, SearchCreate, SearchUpdate
from .runner import RunError
from .scoring import SCORE_VERSION
from .services import Services, build_services
from .store import NotFound, to_utc_iso
from .urls import url_for_search

log = logging.getLogger("kerjaradar.api")


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, headers: dict[str, str] | None = None, **extra: Any):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers
        self.extra = extra


def _error(status_code: int, code: str, message: str, headers: dict[str, str] | None = None, **extra: Any) -> JSONResponse:
    body = {"error": {"code": code, "message": message}, **extra}
    return JSONResponse(jsonable_encoder(body), status_code=status_code, headers=headers)


_HTTP_CODES = {401: "unauthorized", 404: "not_found", 405: "method_not_allowed"}


def create_app(config: Config | None = None, services: Services | None = None) -> FastAPI:
    owns_services = services is None
    if services is None:
        services = build_services(config or Config.from_env())
    config = services.config

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if owns_services:
            services.close()

    app = FastAPI(
        title="KerjaRadar API",
        version=__version__,
        description="LinkedIn job search for n8n. Send `X-API-Key` on every /api request.",
        lifespan=lifespan,
    )
    app.state.services = services

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status_code, exc.code, exc.message, exc.headers, **exc.extra)

    @app.exception_handler(RunError)
    async def _run_error(_: Request, exc: RunError) -> JSONResponse:
        headers = None
        if "retry_after_seconds" in exc.extra:
            headers = {"Retry-After": str(exc.extra["retry_after_seconds"])}
        return _error(exc.status_code, exc.code, exc.message, headers, **exc.extra)

    @app.exception_handler(NotFound)
    async def _not_found(_: Request, exc: NotFound) -> JSONResponse:
        return _error(404, "not_found", str(exc))

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": list(error.get("loc", ())), "msg": error.get("msg", ""), "type": error.get("type", "")}
            for error in exc.errors()
        ]
        first = details[0] if details else {"loc": [], "msg": "invalid request"}
        where = ".".join(str(part) for part in first["loc"] if part != "body")
        message = f"{where}: {first['msg']}" if where else first["msg"]
        return _error(422, "validation_error", message, details=details)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error(exc.status_code, _HTTP_CODES.get(exc.status_code, "http_error"), str(exc.detail), exc.headers)

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error")
        return _error(500, "internal_error", "internal server error")

    # ------------------------------------------------------------------ system

    @app.get("/health", tags=["system"])
    def health() -> JSONResponse:
        try:
            db_ok = services.store.ping()
        except Exception:  # noqa: BLE001
            db_ok = False
        body = {
            "status": "ok" if db_ok else "error",
            "version": config.app_version,
            "active_run": services.gate.active_run,
            "login_in_progress": services.gate.login_active,
        }
        return JSONResponse(body, status_code=200 if db_ok else 503)

    api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, description="API_KEY from .env")

    def require_key(key: str | None = Depends(api_key_header)) -> None:
        if not key or not hmac.compare_digest(key.encode("utf-8"), config.api_key.encode("utf-8")):
            raise ApiError(401, "unauthorized", "missing or invalid X-API-Key")

    api = APIRouter(prefix="/api", dependencies=[Depends(require_key)])

    # ------------------------------------------------------------------ session

    @api.get("/session", tags=["session"])
    def session_status() -> dict[str, Any]:
        return services.session.status()

    @api.post("/session/check", tags=["session"])
    def session_check() -> dict[str, Any]:
        return services.session.check()

    @api.post("/session/login/start", tags=["session"])
    def session_login_start() -> dict[str, Any]:
        return services.session.login_start()

    @api.post("/session/login/finish", tags=["session"])
    def session_login_finish() -> dict[str, Any]:
        return services.session.login_finish()

    # ------------------------------------------------------------------ searches

    def with_url(search: dict[str, Any]) -> dict[str, Any]:
        search["search_url"] = url_for_search(search)
        return search

    @api.get("/searches", tags=["searches"])
    def list_searches(active: bool | None = None) -> dict[str, Any]:
        searches = [with_url(search) for search in services.store.list_searches(active)]
        return {"count": len(searches), "searches": searches}

    @api.post("/searches", tags=["searches"], status_code=201)
    def create_search(body: SearchCreate) -> dict[str, Any]:
        return with_url(services.store.create_search(body.to_store()))

    @api.get("/searches/{search_id}", tags=["searches"])
    def get_search(search_id: str) -> dict[str, Any]:
        return with_url(services.store.get_search(search_id))

    @api.patch("/searches/{search_id}", tags=["searches"])
    def update_search(search_id: str, body: SearchUpdate) -> dict[str, Any]:
        return with_url(services.store.update_search(search_id, body.to_store()))

    @api.delete("/searches/{search_id}", tags=["searches"])
    def delete_search(search_id: str) -> dict[str, Any]:
        return with_url(services.store.update_search(search_id, {"active": False}))

    # ------------------------------------------------------------------ runs

    @api.post("/runs", tags=["runs"], status_code=202)
    def start_run(body: RunCreate | None = None) -> dict[str, Any]:
        body = body or RunCreate()
        return services.runner.start(
            search_ids=body.search_ids,
            adhoc=body.adhoc.model_dump() if body.adhoc else None,
            url=body.url,
            callback_url=body.callback_url,
        )

    @api.get("/runs", tags=["runs"])
    def list_runs(limit: Annotated[int, Query(ge=1, le=100)] = 20) -> dict[str, Any]:
        runs = services.store.list_runs(limit)
        return {"count": len(runs), "runs": runs}

    @api.get("/runs/{run_id}", tags=["runs"])
    def get_run(run_id: str) -> dict[str, Any]:
        return services.store.get_run(run_id)

    @api.post("/runs/{run_id}/cancel", tags=["runs"], status_code=202)
    def cancel_run(run_id: str) -> dict[str, Any]:
        return services.runner.cancel(run_id)

    # ------------------------------------------------------------------ jobs

    @api.get("/jobs", tags=["jobs"])
    def list_jobs(
        run_id: str | None = None,
        search_id: str | None = None,
        only_new: bool = False,
        since: str | None = None,
        min_score: Annotated[int | None, Query(ge=0, le=100)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        include_description: bool = False,
    ) -> dict[str, Any]:
        since_utc = None
        if since:
            try:
                since_utc = to_utc_iso(since)
            except ValueError:
                raise ApiError(422, "validation_error", "since must be an ISO-8601 timestamp") from None
        jobs = services.store.list_jobs(
            score_version=SCORE_VERSION,
            run_id=run_id,
            search_id=search_id,
            only_new=only_new,
            since=since_utc,
            min_score=min_score,
            limit=limit,
            include_description=include_description,
        )
        return {"count": len(jobs), "jobs": jobs}

    @api.get("/jobs/{job_id}", tags=["jobs"])
    def get_job(job_id: str) -> dict[str, Any]:
        return services.store.get_job(job_id)

    app.include_router(api)
    return app
