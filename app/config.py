"""Settings read from .env. Every token is left blank on purpose: paste yours in
.env or on the dashboard's Settings > Tokens page (stored encrypted)."""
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
    QUEUE_POLL_SECONDS: float = 0.5
    MOCK_SEND: bool = True  # True = never call Meta, log sends instead
    OWNER_ALERT_EMAIL: str = ""
    SMTP_URL: str = ""


settings = Settings()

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
