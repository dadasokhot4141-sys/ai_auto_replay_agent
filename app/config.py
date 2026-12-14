"""Settings read from environment variables (or .env). Every token is left blank on purpose:
paste yours in .env or on the dashboard's Channels & tokens page (stored encrypted).

With APP_ENV=production the app refuses to start until the required secrets are set
(see `production_problems`)."""
import base64
import binascii

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    APP_ENV: str = "development"
    SECRET_KEY: str = "change-me-in-production"
    FERNET_KEY: str = ""
    DATABASE_URL: str = "sqlite:///./data/app.db"
    TIMEZONE: str = "Asia/Kolkata"

    # Meta (Instagram, Messenger, WhatsApp)
    GRAPH_API_VERSION: str = "v23.0"
    META_APP_ID: str = ""
    META_APP_SECRET: str = ""
    META_VERIFY_TOKEN: str = ""
    META_PAGE_ID: str = ""
    META_PAGE_ACCESS_TOKEN: str = ""
    INSTAGRAM_BUSINESS_ACCOUNT_ID: str = ""
    INSTAGRAM_ACCESS_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""

    # AI
    LLM_PROVIDER: str = "auto"  # auto (Ollama if running, else templates) | ollama | claude | openai | none
    OLLAMA_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "llama3.1:8b"
    OLLAMA_EMBED_MODEL: str = "nomic-embed-text"
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-sonnet-5-5"
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"
    PUBLIC_BASE_URL: str = ""  # https URL of this app, shown as the webhook URL on Settings

    # Behaviour
    FAQ_MATCH_THRESHOLD: float = 0.55
    QUEUE_WORKER: bool = True  # run the message-queue worker thread inside the web process
    RUN_SCHEDULER: bool = True  # run follow-up / alert jobs inside the web process
    QUEUE_POLL_SECONDS: float = 0.5
    QUEUE_STALE_MINUTES: int = 10  # a job "running" longer than this is put back in the queue

    # Production / operations
    LOG_LEVEL: str = "INFO"
    SETUP_TOKEN: str = ""  # production: needed on /setup to create the first owner account
    ALLOWED_HOSTS: str = ""  # comma-separated host names; empty = any
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_LOGIN_PER_MINUTE: int = 10
    RATE_LIMIT_WEBHOOK_PER_MINUTE: int = 600
    RATE_LIMIT_API_PER_MINUTE: int = 120
    MAX_BODY_BYTES: int = 2_000_000
    WORKER_HEARTBEAT_MAX_AGE: int = 120  # seconds; /ready fails when the worker is silent longer
    MOCK_SEND: bool = True  # True = never call Meta, log sends instead
    OWNER_ALERT_EMAIL: str = ""
    SMTP_URL: str = ""


settings = Settings()

DEFAULT_SECRET_PREFIX = "change-me"


def is_production() -> bool:
    return settings.APP_ENV.lower() == "production"


def _valid_fernet(key: str) -> bool:
    try:
        return len(base64.urlsafe_b64decode(key.encode())) == 32
    except (binascii.Error, ValueError):
        return False


def production_problems(s: Settings | None = None) -> list[str]:
    """Settings that make a production start unsafe. Empty list = OK."""
    s = s or settings
    problems = []
    if not s.SECRET_KEY or s.SECRET_KEY.startswith(DEFAULT_SECRET_PREFIX) or len(s.SECRET_KEY) < 32:
        problems.append("SECRET_KEY must be a random value of at least 32 characters "
                        "(scripts/setup-env.sh makes one).")
    if not s.FERNET_KEY or not _valid_fernet(s.FERNET_KEY):
        problems.append("FERNET_KEY must be set to a Fernet key (scripts/setup-env.sh makes one). "
                        "It encrypts your Meta and AI tokens in the database.")
    if s.DATABASE_URL.startswith("sqlite"):
        problems.append("DATABASE_URL must point at PostgreSQL in production, not SQLite.")
    if s.PUBLIC_BASE_URL and not s.PUBLIC_BASE_URL.startswith("https://"):
        problems.append("PUBLIC_BASE_URL must start with https:// (Meta only calls https webhooks).")
    if s.LLM_PROVIDER.lower() == "auto":
        problems.append("LLM_PROVIDER must be chosen explicitly in production: claude, openai, ollama or none.")
    return problems

# Tokens the owner can paste on the Settings > Tokens page. Value from the page wins over .env.
TOKEN_FIELDS: list[tuple[str, str, str]] = [
    ("META_APP_SECRET", "Meta app secret", "Meta app dashboard > App settings > Basic"),
    ("META_VERIFY_TOKEN", "Webhook verify token", "Any random string; paste the same in the Meta webhook setup"),
    ("META_PAGE_ID", "Facebook Page ID", "Page > About > Page transparency"),
    ("META_PAGE_ACCESS_TOKEN", "Facebook Page access token", "Business settings > System users > Generate token"),
    ("INSTAGRAM_BUSINESS_ACCOUNT_ID", "Instagram business account ID", "GET /{page-id}?fields=instagram_business_account"),
    ("INSTAGRAM_ACCESS_TOKEN", "Instagram access token", "Leave blank to reuse the Page token"),
    ("WHATSAPP_PHONE_NUMBER_ID", "WhatsApp phone number ID", "WhatsApp > API setup"),
    ("WHATSAPP_BUSINESS_ACCOUNT_ID", "WhatsApp business account ID", "WhatsApp > API setup"),
    ("WHATSAPP_ACCESS_TOKEN", "WhatsApp access token", "System user token with whatsapp_business_messaging"),
    ("ANTHROPIC_API_KEY", "Claude API key", "console.anthropic.com (only if LLM_PROVIDER=claude)"),
    ("OPENAI_API_KEY", "OpenAI API key", "platform.openai.com (only if LLM_PROVIDER=openai)"),
]
SECRET_FIELDS = {"META_APP_SECRET", "META_PAGE_ACCESS_TOKEN", "INSTAGRAM_ACCESS_TOKEN",
                 "WHATSAPP_ACCESS_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"}
