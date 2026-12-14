"""Production hardening: config checks, login/setup, rate limits, headers, health, errors,
admin commands, SQLite import, Claude SDK call, worker recovery."""
import json
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import create_engine, select, text

from app import config
from app.config import Settings, production_problems
from app.models import FAQ, BusinessProfile, Job, Setting, User, utcnow

GOOD = dict(APP_ENV="production", SECRET_KEY="x" * 40,
            FERNET_KEY="ZmDfcTF7_60GrrY167zsiPd67pEvs0aGOv2oasOM1Pg=",
            DATABASE_URL="postgresql://u:p@db/dada", PUBLIC_BASE_URL="https://dada.example.com",
            LLM_PROVIDER="claude")


def _csrf(client, path):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)


# ---------- config ----------
def test_production_config_accepts_good_settings():
    assert production_problems(Settings(_env_file=None, **GOOD)) == []


@pytest.mark.parametrize("field,value,needle", [
    ("SECRET_KEY", "change-me-in-production", "SECRET_KEY"),
    ("SECRET_KEY", "short", "SECRET_KEY"),
    ("FERNET_KEY", "", "FERNET_KEY"),
    ("FERNET_KEY", "not-a-key", "FERNET_KEY"),
    ("DATABASE_URL", "sqlite:///./data/app.db", "PostgreSQL"),
    ("PUBLIC_BASE_URL", "http://dada.example.com", "https"),
    ("LLM_PROVIDER", "auto", "LLM_PROVIDER"),
])
def test_production_config_rejects_unsafe(field, value, needle):
    problems = production_problems(Settings(_env_file=None, **{**GOOD, field: value}))
    assert any(needle in p for p in problems)


def test_app_refuses_to_start_with_default_secret(monkeypatch):
    from app import main
    monkeypatch.setattr(config.settings, "APP_ENV", "production")
    monkeypatch.setattr(config.settings, "SECRET_KEY", "change-me-in-production")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        main.create_app()


def test_postgres_url_normalized():
    from app.db import normalize_url
    assert normalize_url("postgres://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_url("postgresql://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_url("sqlite:///x.db") == "sqlite:///x.db"


def test_demo_seeder_refuses_production(monkeypatch):
    from app import demo
    monkeypatch.setattr(config.settings, "APP_ENV", "production")
    with pytest.raises(SystemExit, match="production"):
        demo.seed()


# ---------- setup + login ----------
def test_setup_closed_in_production_without_token(client, db, monkeypatch):
    monkeypatch.setattr(config.settings, "APP_ENV", "production")
    monkeypatch.setattr(config.settings, "SETUP_TOKEN", "")
    page = client.get("/setup").text
    assert "app.manage create-owner" in page
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text)
    # no form at all, and a forged POST does not create a user
    r = client.post("/setup", data={"email": "x@y.z", "password": "longenough123", "csrf": token.group(1) if token else ""})
    assert r.status_code in (303, 400)
    assert db.query(User).count() == 0


def test_setup_needs_token_in_production(client, db, monkeypatch):
    monkeypatch.setattr(config.settings, "APP_ENV", "production")
    monkeypatch.setattr(config.settings, "SETUP_TOKEN", "open-sesame-123")
    csrf = _csrf(client, "/setup")
    bad = client.post("/setup", data={"email": "o@x.com", "password": "longenough123", "setup_token": "nope",
                                      "csrf": csrf}, follow_redirects=False)
    assert bad.headers["location"] == "/setup" and db.query(User).count() == 0
    ok = client.post("/setup", data={"email": "o@x.com", "password": "longenough123",
                                     "setup_token": "open-sesame-123", "csrf": csrf}, follow_redirects=False)
    assert ok.headers["location"] == "/profile" and db.query(User).count() == 1


def test_short_password_refused(client, db):
    csrf = _csrf(client, "/setup")
    client.post("/setup", data={"email": "o@x.com", "password": "short1", "csrf": csrf})
    assert db.query(User).count() == 0


def test_login_locks_after_five_wrong_passwords(auth):
    auth.get("/logout")
    csrf = _csrf(auth, "/login")
    for _ in range(5):
        r = auth.post("/login", data={"email": "owner@example.com", "password": "wrong-pass", "csrf": csrf})
        assert "Wrong email or password" in r.text
    r = auth.post("/login", data={"email": "owner@example.com", "password": "password123", "csrf": csrf})
    assert "Too many wrong passwords" in r.text


def test_login_rate_limited_per_ip(client, sample, monkeypatch):
    monkeypatch.setattr(config.settings, "RATE_LIMIT_LOGIN_PER_MINUTE", 3)
    codes = [client.post("/login", data={"email": f"a{i}@b.c", "password": "x", "csrf": "x"}).status_code
             for i in range(5)]
    assert codes[-1] == 429


def test_password_change_logs_out_other_sessions(auth, db):
    from fastapi.testclient import TestClient
    from app.main import app
    other = TestClient(app)
    csrf = _csrf(other, "/login")
    other.post("/login", data={"email": "owner@example.com", "password": "password123", "csrf": csrf})
    assert other.get("/review", follow_redirects=False).status_code == 200
    r = auth.post("/account/password", data={"current": "password123", "new": "brand-new-pass-1",
                                             "confirm": "brand-new-pass-1", "csrf": auth.csrf})
    assert "Password changed" in r.text
    assert auth.get("/review", follow_redirects=False).status_code == 200  # this device stays in
    assert other.get("/review", follow_redirects=False).headers["location"] == "/login"


def test_team_member_add_and_remove(auth, db):
    r = auth.post("/account/users", data={"email": "helper@example.com", "password": "helper-pass-1",
                                          "csrf": auth.csrf})
    assert "Login created" in r.text
    helper = db.scalar(select(User).where(User.email == "helper@example.com"))
    assert helper is not None
    auth.post(f"/account/users/{helper.id}/delete", data={"csrf": auth.csrf})
    db.expire_all()
    assert db.scalar(select(User).where(User.email == "helper@example.com")) is None
    assert "Account" in auth.get("/account").text


# ---------- headers, health, errors ----------
def test_security_headers_and_request_id(client):
    r = client.get("/health")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Request-ID"]
    assert client.get("/health", headers={"X-Request-ID": "abc123"}).headers["X-Request-ID"] == "abc123"


def test_ready_checks_database(client):
    r = client.get("/ready")
    assert r.status_code == 200 and r.json()["checks"]["database"] == "ok"


def test_ready_fails_without_worker_heartbeat(client, monkeypatch):
    monkeypatch.setattr(config.settings, "APP_ENV", "staging")
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["checks"]["worker"] == "never started"


def test_errors_html_for_pages_json_for_api(client):
    page = client.get("/no-such-page")
    assert page.status_code == 404 and "That page does not exist" in page.text and "<html" in page.text
    api = client.get("/api/nothing")
    assert api.status_code == 404 and api.json()["error"]


def test_unhandled_error_is_logged_and_friendly(client, monkeypatch, caplog):
    monkeypatch.setattr("app.web.utcnow", lambda: 1 / 0)
    r = client.get("/health")
    assert r.status_code == 500 and r.json()["request_id"]
    assert "ZeroDivisionError" not in r.text
    assert any("unhandled error" in rec.getMessage() for rec in caplog.records)


def test_oversized_body_refused(client):
    r = client.post("/webhook", content=b"x" * 10, headers={"Content-Length": str(10_000_000)})
    assert r.status_code == 413


def test_webhook_bad_json_with_valid_signature(client, sample):
    from tests.test_webhook import sign
    body = b"not json"
    r = client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sign(body)})
    assert r.status_code == 400


def test_webhook_refused_when_no_app_secret(client, sample, monkeypatch):
    from tests.test_webhook import sign
    monkeypatch.setattr(config.settings, "META_APP_SECRET", "")
    body = b"{}"
    assert client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sign(body)}).status_code == 403


# ---------- admin commands ----------
def test_manage_create_reset_list(db, capsys):
    from app import manage
    from app.security import verify_password
    manage.create_owner("Boss@Example.com", "first-pass-123")
    with pytest.raises(SystemExit):
        manage.create_owner("boss@example.com", "first-pass-123")
    manage.reset_password("boss@example.com", "second-pass-123")
    db.expire_all()
    u = db.scalar(select(User).where(User.email == "boss@example.com"))
    assert verify_password("second-pass-123", u.password_hash)
    manage.list_users()
    assert "boss@example.com" in capsys.readouterr().out


def test_import_sqlite_copies_business_not_logins_or_tokens(db, tmp_path):
    from app import manage
    from app.db import Base
    src_url = f"sqlite:///{tmp_path}/local.db"
    src = create_engine(src_url)
    Base.metadata.create_all(src)
    with src.begin() as c:
        c.execute(BusinessProfile.__table__.insert(), [{"id": 1, "name": "BrihatLabs", "description": "", "website": "",
            "instagram_handle": "", "tone": "", "audience": "", "brand_notes": "", "hours_json": {},
            "timezone": "Asia/Kolkata", "products_json": [{"name": "MockNowAI", "price": "₹999"}],
            "sensitive_topics_json": [], "outside_hours_message": "", "customer_agent_name": "Dada",
            "order_link": "", "auto_send_enabled": False, "auto_follow_up_enabled": False, "llm_enabled": True,
            "approval_mode": "review_all", "whatsapp_template": "", "whatsapp_template_lang": "en",
            "onboarding_json": {}, "created_at": utcnow(), "updated_at": utcnow()}])
        c.execute(FAQ.__table__.insert(), [{"id": 7, "business_id": 1, "question": "Price?", "answer": "₹999",
                                            "tags": "", "active": True, "updated_at": utcnow()}])
        c.execute(Setting.__table__.insert(), [{"key": "token:META_APP_SECRET", "value": "enc", "updated_at": utcnow()},
                                               {"key": "pending_alerted_upto", "value": "3", "updated_at": utcnow()}])
        c.execute(User.__table__.insert(), [{"id": 1, "email": "demo@example.com", "password_hash": "x",
                                             "created_at": utcnow()}])
    from app.profile import get_profile
    get_profile(db)  # the dashboard made an empty profile before the import
    db.commit()
    from app.audit import audit
    audit(db, "manage", "create", "user", None)  # server already logged something (id 1)
    db.commit()
    with src.begin() as c:
        c.execute(text("INSERT INTO audit_log (id, actor, action, entity, detail_json, created_at) "
                       "VALUES (1, 'system', 'inbound', 'message', '{}', '2026-12-01')"))
    manage.import_sqlite(f"{tmp_path}/local.db", include_history=True)
    db.expire_all()
    from app.models import AuditLog
    assert db.query(AuditLog).count() == 2
    assert db.scalar(select(BusinessProfile.name)) == "BrihatLabs"
    assert db.query(FAQ).count() == 1
    assert db.get(Setting, "token:META_APP_SECRET") is None and db.get(Setting, "pending_alerted_upto")
    assert db.query(User).count() == 0
    # new rows get fresh ids after the copied ones
    db.add(FAQ(business_id=1, question="New", answer="Yes"))
    db.commit()
    assert db.scalar(select(BusinessProfile.id)) == 1
    with pytest.raises(SystemExit, match="already has"):
        manage.import_sqlite(f"{tmp_path}/local.db")


# ---------- Claude through the SDK ----------
class _FakeClaude:
    """Stands in for anthropic.Anthropic (the SDK's own HTTP client is not httpx, so respx
    cannot intercept it). Records the call and returns what the test sets."""
    calls: list = []
    reply = None
    error = None

    def __init__(self, **kw):
        self.init = kw
        self.messages = self.beta = self
        self.beta.messages = self

    def create(self, **kw):
        _FakeClaude.calls.append(kw)
        if _FakeClaude.error:
            raise _FakeClaude.error
        return _FakeClaude.reply


def _msg(text_, stop="end_turn"):
    from types import SimpleNamespace as NS
    return NS(stop_reason=stop, content=[NS(type="thinking", thinking=""), NS(type="text", text=text_)])


@pytest.fixture()
def fake_claude(monkeypatch):
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", _FakeClaude)
    monkeypatch.setattr(config.settings, "LLM_PROVIDER", "claude")
    monkeypatch.setattr(config.settings, "ANTHROPIC_API_KEY", "sk-test")
    _FakeClaude.calls, _FakeClaude.reply, _FakeClaude.error = [], None, None
    return _FakeClaude


def test_claude_call_uses_sdk_without_temperature(fake_claude, monkeypatch):
    from app import llm
    monkeypatch.setattr(config.settings, "ANTHROPIC_MODEL", "claude-sonnet-5-5")
    fake_claude.reply = _msg("We open at 9.")
    assert llm.generate("sys", "When do you open?", max_tokens=300) == "We open at 9."
    kw = fake_claude.calls[-1]
    assert "temperature" not in kw and kw["fallbacks"] == "default"
    assert kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert kw["output_config"] == {"effort": "low"} and kw["max_tokens"] >= 4000
    assert kw["system"] == "sys" and kw["model"] == "claude-sonnet-5-5"


def test_claude_haiku_has_no_fallback_param(fake_claude, monkeypatch):
    from app import llm
    monkeypatch.setattr(config.settings, "ANTHROPIC_MODEL", "claude-haiku-5-5")
    fake_claude.reply = _msg("Hi")
    assert llm.generate("sys", "hi") == "Hi"
    assert "fallbacks" not in fake_claude.calls[-1]


def test_claude_refusal_or_error_falls_back_to_templates(fake_claude):
    import anthropic
    from app import llm
    fake_claude.reply = _msg("", stop="refusal")
    assert llm.generate("sys", "hi") is None
    fake_claude.error = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
    assert llm.generate("sys", "hi") is None


def test_real_sdk_accepts_the_arguments_we_send():
    """Guards against SDK upgrades renaming parameters."""
    import inspect
    from anthropic.resources.beta.messages import Messages
    params = inspect.signature(Messages.create).parameters
    assert {"fallbacks", "betas", "output_config", "system", "max_tokens"} <= set(params)


# ---------- worker ----------
def test_recover_stale_only_touches_old_running_jobs(db):
    from app import jobqueue
    old = Job(kind="inbound", status="running", started_at=utcnow() - timedelta(minutes=30))
    fresh = Job(kind="inbound", status="running", started_at=utcnow())
    db.add_all([old, fresh])
    db.commit()
    assert jobqueue.recover_stale(db) == 1
    db.refresh(old)
    db.refresh(fresh)
    assert old.status == "queued" and fresh.status == "running"


def test_heartbeat(db):
    from app import jobqueue
    assert jobqueue.heartbeat_age(db) is None
    jobqueue.beat(db)
    assert jobqueue.heartbeat_age(db) < 5


def test_manage_migrate_upgrades_old_local_database(tmp_path):
    """Fresh process (models not yet imported), like run-demo.bat on an existing data/app.db."""
    import os
    import subprocess
    import sys
    from app.db import Base
    path = tmp_path / "app.db"
    eng = create_engine(f"sqlite:///{path}")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE business_profile (id INTEGER PRIMARY KEY, name VARCHAR(200))"))
        c.execute(text("INSERT INTO business_profile (id, name) VALUES (1, 'BrihatLabs')"))
    env = {**os.environ, "APP_ENV": "development", "DATABASE_URL": f"sqlite:///{path}"}
    out = subprocess.run([sys.executable, "-m", "app.manage", "migrate"], env=env, capture_output=True, text=True,
                         cwd=os.path.dirname(os.path.dirname(__file__)))
    assert out.returncode == 0, out.stderr[-2000:]
    with eng.connect() as c:
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0002_indexes"
        assert c.execute(text("SELECT name FROM business_profile")).scalar() == "BrihatLabs"
    assert set(Base.metadata.tables) <= set(__import__("sqlalchemy").inspect(eng).get_table_names())
