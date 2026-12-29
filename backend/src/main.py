from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from src.admin.router import router as admin_router
from src.admin.users_router import router as admin_users_router
from src.auth.router import router as auth_router
from src.claims.router import router as claims_router
from src.core.audit_maintenance import ensure_audit_partitions
from src.core.config import get_settings
from src.core.db import SessionLocal
from src.core.errors import ApiError
from src.core.logging import new_request_id, request_id_var, setup_logging
from src.internal.router import router as internal_router
from src.notifications.router import router as notifications_router
from src.offers.router import retailer_router
from src.offers.router import router as offers_router
from src.offers.saved_router import router as saved_offers_router
from src.referrals.router import router as referrals_router
from src.reports.router import router as reports_router
from src.stores.cashback_router import balances_router as store_cashback_balances_router
from src.stores.cashback_router import grants_router as store_cashback_grants_router
from src.stores.cashback_router import router as store_cashback_router
from src.stores.catalog_router import router as store_catalog_router
from src.stores.receipts_router import router as store_receipts_router
from src.stores.router import router as store_me_router
from src.stores.router import stores_router
from src.stores.users_router import router as store_users_router
from src.submissions.router import router as submissions_router
from src.support.router import router as support_router
from src.terms.router import router as terms_router
from src.todos.router import router as todos_router
from src.users.router import router as users_router
from src.wallet.router import router as wallet_router

settings = get_settings()
setup_logging()


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # Roll the audit partition horizon forward once per process/day; failures
    # are logged by type only and do not block startup (default partition catches rows).
    ensure_audit_partitions()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=_lifespan)
    # Trust X-Forwarded-* only from trusted proxies (nginx); run uvicorn with --proxy-headers in prod.
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=list(settings.trusted_proxy_hosts))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Accept", "Authorization", "Content-Type", "X-CSRF-Token", "X-Requested-With"],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id_var.set(new_request_id())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id_var.get()
        # Security headers (defence-in-depth; TLS/HSTS normally terminated at the edge).
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=()")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if settings.environment == "production":
            response.headers.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains; preload")
        if response.headers.get("content-type", "").startswith("application/json"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        try:
            from src.core import metrics  # noqa: PLC0415

            if exc.status_code == 401:
                metrics.inc("auth_failures_total", {"kind": "unauthenticated"})
            elif exc.status_code == 403:
                metrics.inc("auth_failures_total", {"kind": "forbidden"})
            if "CSRF token missing or invalid" in (exc.message or ""):
                metrics.inc("csrf_failures_total")
            if exc.code in ("not_requested", "reference_in_use"):
                metrics.inc("payout_failures_total", {"code": exc.code})
        except Exception:  # noqa: BLE001
            pass
        response = JSONResponse(status_code=exc.status_code, content=exc.to_payload())
        # Standard backoff signal so clients honor server pacing instead of
        # blind exponential retry (retry-storm prevention).
        retry_after = (getattr(exc, "extra", None) or {}).get("retry_after_seconds")
        if isinstance(retry_after, int) and retry_after > 0:
            response.headers["Retry-After"] = str(retry_after)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        code = {401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "method_not_allowed", 429: "rate_limited"}.get(
            exc.status_code, "http_error"
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "message": str(exc.detail), "error": {"code": code, "message": str(exc.detail)}},
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        # Never leak SQL, stack traces, table names, paths, or secrets to the client,
        # and keep sensitive values out of logs. Log only error type + request id.
        logger = __import__("logging").getLogger("vasoolkaro.api")
        logger.error("unhandled error", extra={"request_id": request_id_var.get(), "error_type": type(exc).__name__})
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "message": "Internal server error.",
                "error": {"code": "internal_error", "message": "Internal server error."},
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first.get("loc", []) if part != "body")
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "message": f"Invalid request: {loc or 'body'}.",
                "error": {"code": "invalid_input", "message": f"Invalid request: {loc or 'body'}."},
            },
        )

    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(users_router, prefix="/api/v1")
    app.include_router(offers_router, prefix="/api/v1")
    app.include_router(saved_offers_router, prefix="/api/v1")
    app.include_router(retailer_router, prefix="/api/v1")
    app.include_router(claims_router, prefix="/api/v1")
    app.include_router(wallet_router, prefix="/api/v1")
    app.include_router(referrals_router, prefix="/api/v1")
    app.include_router(notifications_router, prefix="/api/v1")
    app.include_router(support_router, prefix="/api/v1")
    app.include_router(todos_router, prefix="/api/v1")
    app.include_router(admin_router, prefix="/api/v1")
    app.include_router(admin_users_router, prefix="/api/v1")
    app.include_router(reports_router, prefix="/api/v1")
    app.include_router(store_me_router, prefix="/api/v1")
    app.include_router(stores_router, prefix="/api/v1")
    app.include_router(store_users_router, prefix="/api/v1")
    app.include_router(store_receipts_router, prefix="/api/v1")
    app.include_router(store_cashback_router, prefix="/api/v1")
    app.include_router(store_cashback_balances_router, prefix="/api/v1")
    app.include_router(store_cashback_grants_router, prefix="/api/v1")
    app.include_router(store_catalog_router, prefix="/api/v1")
    app.include_router(submissions_router, prefix="/api/v1")
    app.include_router(terms_router, prefix="/api/v1")
    app.include_router(internal_router, prefix="/api/v1")

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint():
        from fastapi.responses import PlainTextResponse  # noqa: PLC0415

        from src.core.metrics import prometheus_text  # noqa: PLC0415

        return PlainTextResponse(prometheus_text())

    @app.get("/healthz", include_in_schema=False)
    @app.get("/health", include_in_schema=False)
    def healthz():
        return {"ok": True}

    @app.get("/readyz", include_in_schema=False)
    @app.get("/health/ready", include_in_schema=False)
    def readyz():
        # A database outage is an expected failure mode: report 503 (not a
        # 500 "unhandled error") so load balancers drain this instance.
        try:
            with SessionLocal() as db:
                db.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001
            from fastapi.responses import JSONResponse  # noqa: PLC0415

            return JSONResponse(
                status_code=503,
                content={"success": False, "ok": False, "error": {"code": "not_ready", "message": "Database unavailable."}},
            )
        return {"ok": True}

    return app


app = create_app()
