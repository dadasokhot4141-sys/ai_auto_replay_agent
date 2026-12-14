"""One-line JSON logs (easy to search with `docker compose logs`), with the request id."""
import contextvars
import json
import logging

request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        out = {"t": self.formatTime(record), "lvl": record.levelname, "log": record.name,
               "msg": record.getMessage()}
        rid = request_id.get()
        if rid:
            out["rid"] = rid
        for key in ("method", "path", "status", "ms", "ip"):
            if hasattr(record, key):
                out[key] = getattr(record, key)
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False)


def setup_logging(level: str = "INFO") -> None:
    h = logging.StreamHandler()
    h.setFormatter(JsonFormatter())
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), handlers=[h], force=True)
    # our own request log replaces uvicorn's access log; keep its errors
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("httpx", "httpcore", "apscheduler.executors.default", "alembic.runtime.plugins"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
