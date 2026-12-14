"""LLM access. Every call returns None on any failure so callers fall back to templates.

LLM_PROVIDER=auto (the run-demo default) uses Ollama when it answers at OLLAMA_URL with
OLLAMA_MODEL pulled, and templates otherwise. The check is cached for 60 seconds, so starting
Ollama while the app runs switches AI on without a restart."""
import logging
import time

import httpx
from sqlalchemy.orm import Session

from .config import settings
from .security import get_token

log = logging.getLogger("llm")
TIMEOUT = 60.0


_probe: dict = {"at": 0.0, "ok": False, "detail": ""}


def ollama_status(force: bool = False) -> dict:
    """{"ok": bool, "detail": str}: is Ollama reachable with the configured model pulled?"""
    if not force and time.monotonic() - _probe["at"] < 60:
        return {"ok": _probe["ok"], "detail": _probe["detail"]}
    ok, detail = False, ""
    try:
        r = httpx.get(f"{settings.OLLAMA_URL}/api/tags", timeout=1.5)
        r.raise_for_status()
        names = [m.get("name", "") for m in r.json().get("models", [])]
        want = settings.OLLAMA_MODEL
        ok = want in names or f"{want}:latest" in names or (
            ":" not in want and any(n.startswith(want + ":") for n in names))
        detail = (f"Ollama connected ({want})" if ok
                  else f"Ollama is running but {want} is not pulled. Run: ollama pull {want}")
    except Exception as e:  # noqa: BLE001
        detail = f"Ollama not reachable at {settings.OLLAMA_URL} ({type(e).__name__})"
    _probe.update(at=time.monotonic(), ok=ok, detail=detail)
    return {"ok": ok, "detail": detail}


def provider() -> str:
    """The provider in use right now: ollama | claude | openai | none."""
    p = settings.LLM_PROVIDER.lower()
    if p == "auto":
        return "ollama" if ollama_status()["ok"] else "none"
    return p if p in ("ollama", "claude", "openai") else "none"


def available() -> bool:
    return provider() != "none"


def status() -> dict:
    p = provider()
    if p == "ollama":
        st = ollama_status()
        return {"on": st["ok"] or settings.LLM_PROVIDER.lower() == "ollama", "provider": p,
                "detail": st["detail"]}
    if p == "none":
        detail = "AI off: replies use your FAQ templates"
        if settings.LLM_PROVIDER.lower() == "auto":
            detail += ". " + ollama_status()["detail"]
        return {"on": False, "provider": p, "detail": detail}
    return {"on": True, "provider": p, "detail": f"{p} ({settings.ANTHROPIC_MODEL if p == 'claude' else settings.OPENAI_MODEL})"}


def generate(system: str, user: str, db: Session | None = None, max_tokens: int = 300,
             temperature: float = 0.3, json_mode: bool = False) -> str | None:
    provider_ = provider()
    try:
        if provider_ == "ollama":
            body = {"model": settings.OLLAMA_MODEL, "stream": False,
                    "options": {"temperature": temperature, "num_predict": max_tokens},
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
            if json_mode:
                body["format"] = "json"
            r = httpx.post(f"{settings.OLLAMA_URL}/api/chat", timeout=TIMEOUT, json=body)
            r.raise_for_status()
            text = r.json().get("message", {}).get("content", "")
        elif provider_ == "claude":
            text = _claude(system, user, db, max_tokens)
        elif provider_ == "openai":
            key = get_token(db, "OPENAI_API_KEY")
            if not key:
                return None
            r = httpx.post("https://api.openai.com/v1/chat/completions", timeout=TIMEOUT,
                           headers={"Authorization": f"Bearer {key}"},
                           json={"model": settings.OPENAI_MODEL, "max_tokens": max_tokens,
                                 "temperature": temperature,
                                 "messages": [{"role": "system", "content": system},
                                              {"role": "user", "content": user}]})
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"]
        else:
            return None
    except Exception as e:  # noqa: BLE001 - LLM failure must never block the operator
        log.warning("LLM call failed: %s", e)
        return None
    text = (text or "").strip()
    return text or None


# Models that accept the server-side refusal fallback (falls back to another Claude model
# instead of returning nothing when a safety classifier declines).
_FALLBACK_MODELS = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5")


def _claude(system: str, user: str, db: Session | None, max_tokens: int) -> str | None:
    """Claude through the official SDK. Current models take no temperature; adaptive thinking
    stays on at effort "low" (short customer replies), and thinking tokens count toward
    max_tokens, so the cap is raised; channel limits trim the reply afterwards anyway."""
    import anthropic
    key = get_token(db, "ANTHROPIC_API_KEY")
    if not key:
        return None
    client = anthropic.Anthropic(api_key=key, timeout=TIMEOUT, max_retries=2)
    kw = dict(model=settings.ANTHROPIC_MODEL, max_tokens=max(max_tokens * 4, 4000), system=system,
              messages=[{"role": "user", "content": user}], output_config={"effort": "low"})
    try:
        if settings.ANTHROPIC_MODEL.startswith(_FALLBACK_MODELS):
            resp = client.beta.messages.create(**kw, betas=["server-side-fallback-2026-07-01"],
                                               fallbacks="default")
        else:
            resp = client.messages.create(**kw)
    except anthropic.AuthenticationError:
        log.error("Claude API key was refused; check ANTHROPIC_API_KEY")
        return None
    except anthropic.RateLimitError:
        log.warning("Claude rate limit reached after retries; using templates for now")
        return None
    except anthropic.APIStatusError as e:
        log.warning("Claude API error %s (request %s): %s", e.status_code,
                    getattr(e, "request_id", "?"), e.message)
        return None
    except anthropic.APIConnectionError as e:
        log.warning("Claude API not reachable: %s", e)
        return None
    if resp.stop_reason == "refusal":
        log.info("Claude declined this request; using templates")
        return None
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


def embed(text: str) -> list[float] | None:
    if provider() != "ollama":
        return None
    try:
        r = httpx.post(f"{settings.OLLAMA_URL}/api/embeddings", timeout=20.0,
                       json={"model": settings.OLLAMA_EMBED_MODEL, "prompt": text})
        r.raise_for_status()
        vec = r.json().get("embedding")
        return vec if vec else None
    except Exception as e:  # noqa: BLE001
        log.info("embedding unavailable: %s", e)
        return None
