import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from .config import settings
from .db import init_db
from .web import NotLoggedIn, router


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({"t": self.formatTime(record), "lvl": record.levelname, "log": record.name,
                           "msg": record.getMessage()})


def setup_logging():
    h = logging.StreamHandler()
    h.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[h], force=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    Path("data/media").mkdir(parents=True, exist_ok=True)
    init_db()
    sched = worker = None
    if settings.APP_ENV != "test":
        from .scheduler import start
        sched = start(settings.TIMEZONE)
        if settings.QUEUE_WORKER:
            from .jobqueue import Worker
            worker = Worker(settings.QUEUE_POLL_SECONDS).start()
        from . import llm
        logging.getLogger("startup").info("AI: %s", llm.status()["detail"])
    yield
    if worker:
        worker.stop()
    if sched:
        sched.shutdown(wait=False)


def create_app() -> FastAPI:
    setup_logging()
    if settings.APP_ENV == "production" and settings.SECRET_KEY.startswith("change-me"):
        raise RuntimeError("Set a strong SECRET_KEY in .env before running in production.")
    app = FastAPI(title="Kabir Reply Agent", lifespan=lifespan)
    app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY, same_site="lax",
                       https_only=settings.APP_ENV == "production", max_age=14 * 24 * 3600)
    Path("data/media").mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).with_name("static"))), name="static")
    app.mount("/media", StaticFiles(directory="data/media"), name="media")
    app.include_router(router)

    @app.exception_handler(NotLoggedIn)
    async def _login(request: Request, exc: NotLoggedIn):
        return RedirectResponse("/login", status_code=303)

    return app


app = create_app()
