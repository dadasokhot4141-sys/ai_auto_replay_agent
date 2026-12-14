import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import is_production, production_problems, settings
from .db import init_db
from .logs import request_id, setup_logging
from .ratelimit import limiter
from .web import NotLoggedIn, router, templates

log = logging.getLogger("http")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' data: https:; "
                                "style-src 'self' 'unsafe-inline'; script-src 'self'; "
                                "frame-ancestors 'none'; form-action 'self'; base-uri 'self'"),
}
QUIET_PATHS = ("/health", "/ready", "/static/")


def rate_group(path: str, method: str) -> tuple[str, int] | None:
    if method == "POST" and path in ("/login", "/setup"):
        return "login", settings.RATE_LIMIT_LOGIN_PER_MINUTE
    if path == "/webhook":
        return "webhook", settings.RATE_LIMIT_WEBHOOK_PER_MINUTE
    if path.startswith("/api/"):
        return "api", settings.RATE_LIMIT_API_PER_MINUTE
    return None


def wants_json(request: Request) -> bool:
    p = request.url.path
    return (p.startswith(("/api/", "/webhook", "/health", "/ready"))
            or request.headers.get("accept", "").startswith("application/json"))


def error_response(request: Request, status: int, message: str, headers: dict | None = None):
    if wants_json(request):
        return JSONResponse({"error": message, "status": status, "request_id": request_id.get()},
                            status_code=status, headers=headers)
    return templates.TemplateResponse(request, "error.html",
                                      {"status": status, "message": message, "rid": request_id.get()},
                                      status_code=status, headers=headers)


FRIENDLY = {400: "Something in that request was not right.", 403: "You are not allowed to do that.",
            404: "That page does not exist.", 405: "That action is not allowed here.",
            413: "That upload is too large.", 429: "Too many attempts. Wait a minute and try again."}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    sched = worker = None
    if settings.APP_ENV != "test":
        if settings.RUN_SCHEDULER:
            from .scheduler import start
            sched = start(settings.TIMEZONE)
        if settings.QUEUE_WORKER:
            from .jobqueue import Worker
            worker = Worker(settings.QUEUE_POLL_SECONDS).start()
        from . import llm
        logging.getLogger("startup").info(
            "Dada started (env=%s, worker in web=%s, scheduler in web=%s, MOCK_SEND=%s). AI: %s",
            settings.APP_ENV, settings.QUEUE_WORKER, settings.RUN_SCHEDULER, settings.MOCK_SEND,
            llm.status()["detail"])
    app.state.worker = worker
    yield
    if worker:
        worker.stop()
    if sched:
        sched.shutdown(wait=False)


def create_app() -> FastAPI:
    setup_logging(settings.LOG_LEVEL)
    if is_production() and (problems := production_problems()):
        for p in problems:
            logging.getLogger("startup").error("config: %s", p)
        raise RuntimeError("Unsafe production settings: " + " | ".join(problems))
    app = FastAPI(title="Dada Reply Agent", lifespan=lifespan,
                  docs_url=None if is_production() else "/docs", redoc_url=None,
                  openapi_url=None if is_production() else "/openapi.json")
    app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY, same_site="lax",
                       session_cookie="dada_session", https_only=is_production(), max_age=14 * 24 * 3600)
    hosts = [h.strip() for h in settings.ALLOWED_HOSTS.split(",") if h.strip()]
    if hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts + ["localhost", "127.0.0.1"])

    @app.middleware("http")
    async def guard(request: Request, call_next):
        rid = request.headers.get("x-request-id", "")[:64] or uuid.uuid4().hex[:16]
        token = request_id.set(rid)
        start = time.perf_counter()
        path, ip = request.url.path, request.client.host if request.client else "-"
        try:
            length = request.headers.get("content-length")
            if length and length.isdigit() and int(length) > settings.MAX_BODY_BYTES:
                response = error_response(request, 413, FRIENDLY[413])
            elif settings.RATE_LIMIT_ENABLED and (grp := rate_group(path, request.method)):
                allowed, retry = limiter.hit(f"{grp[0]}:{ip}", grp[1])
                if allowed:
                    response = await call_next(request)
                else:
                    log.warning("rate limited", extra={"path": path, "ip": ip})
                    response = error_response(request, 429, FRIENDLY[429], {"Retry-After": str(retry)})
            else:
                response = await call_next(request)
        except Exception:  # noqa: BLE001 - last line of defence: log it, show a friendly page
            log.exception("unhandled error", extra={"method": request.method, "path": path})
            response = error_response(request, 500, "Something went wrong on our side. "
                                      "It has been logged; please try again.")
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if is_production():
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        response.headers["X-Request-ID"] = rid
        if not path.startswith(QUIET_PATHS):
            log.info("%s %s %s", request.method, path, response.status_code,
                     extra={"method": request.method, "path": path, "status": response.status_code,
                            "ms": round((time.perf_counter() - start) * 1000, 1), "ip": ip})
        request_id.reset(token)
        return response

    app.mount("/static", StaticFiles(directory=str(Path(__file__).with_name("static"))), name="static")
    app.include_router(router)

    @app.exception_handler(NotLoggedIn)
    async def _login(request: Request, exc: NotLoggedIn):
        if wants_json(request):
            return JSONResponse({"error": "Log in first.", "status": 401}, status_code=401)
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        msg = exc.detail if isinstance(exc.detail, str) and exc.detail not in (
            "Not Found", "Forbidden", "Method Not Allowed", "Bad Request") else FRIENDLY.get(exc.status_code, str(exc.detail))
        return error_response(request, exc.status_code, msg, getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        fields = ", ".join(str(e.get("loc", ["?"])[-1]) for e in exc.errors())
        return error_response(request, 422, f"Missing or invalid field(s): {fields}.")

    return app


app = create_app()
