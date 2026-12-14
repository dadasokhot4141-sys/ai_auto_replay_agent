"""One-command demo data so the prototype is clickable straight away.

    python -m app.demo            # seed (safe to run twice), FAQ templates for speed
    python -m app.demo --reset    # wipe the demo database first
    python -m app.demo --ai       # let Ollama write the seeded replies too (slower)

Creates the owner login demo@example.com / demo12345, the sample bakery profile with
products, prices, FAQs and an order link, and eight simulated customer conversations
across WhatsApp, Instagram and Messenger: FAQ questions, a price question (becomes an
Interested lead), a ready-to-buy message (hot lead alert with the order link), a refund
complaint and an allergy question (handed to the owner), an Instagram comment, and one
customer who went quiet after our reply two days ago (a follow-up is drafted).
Everything stays in test mode: MOCK_SEND must be true.
"""
import sys
from datetime import timedelta

from sqlalchemy import select

from . import db as dbmod
from .config import settings
from .followups import run_follow_ups
from . import jobqueue
from .inbound import InboundEvent
from .models import Lead, Message, User, utcnow
from .profile import load_sample
from .security import hash_password
from .sender import send_draft

DEMO_EMAIL = "demo@example.com"
DEMO_PASSWORD = "demo12345"

MESSAGES = [
    ("whatsapp", "dm", "wa-919800000001", "Priya", "Hi! What are your opening hours?"),
    ("instagram", "dm", "ig-1001", "rahul.eats", "How much is the red velvet cake?"),
    ("whatsapp", "dm", "wa-919800000003", "Sana", "I want to order a chocolate cake for Friday"),
    ("messenger", "dm", "fb-2001", "Anita Rao", "Do you deliver to Koramangala?"),
    ("whatsapp", "dm", "wa-919800000002", "Vikram", "The cake I got yesterday was broken. I want a refund."),
    ("instagram", "dm", "ig-1002", "meera.k", "Is the chocolate cake nut free? My son is allergic."),
    ("instagram", "comment", "ig-1003", "foodie_blr", "Can I order a custom cake for Saturday?"),
]
QUIET = ("whatsapp", "dm", "wa-919800000004", "Arjun", "How much is the chocolate cake?")


def seed(reset: bool = False, use_ai: bool = False) -> dict:
    if settings.APP_ENV.lower() == "production":
        raise SystemExit("Refusing to seed demo data (and the demo login) with APP_ENV=production.")
    if not settings.MOCK_SEND:
        raise SystemExit("Refusing to seed demo data with MOCK_SEND=false. Use a test database.")
    from . import models  # noqa: F401
    if reset:
        dbmod.Base.metadata.drop_all(dbmod.engine)
    dbmod.init_db()
    s = dbmod.SessionLocal()
    try:
        if not s.scalar(select(User).where(User.email == DEMO_EMAIL)):
            s.add(User(email=DEMO_EMAIL, password_hash=hash_password(DEMO_PASSWORD)))
        p = load_sample(s)
        p.whatsapp_template = p.whatsapp_template or "follow_up_reminder"  # pretend it is approved
        s.commit()
        made = 0
        saved_provider = settings.LLM_PROVIDER
        if not use_ai:
            settings.LLM_PROVIDER = "none"  # seeding stays instant; live messages use the AI
        try:
            for i, (platform, kind, sender, name, text) in enumerate(MESSAGES + [QUIET]):
                ev = InboundEvent(platform=platform, kind=kind, sender_id=sender, sender_name=name, text=text,
                                  post_id="demo-post-1" if kind == "comment" else None,
                                  platform_message_id=f"demo-{i}", source="ad" if i == 2 else "organic",
                                  raw={"demo": True}, via="demo")
                if jobqueue.enqueue_event(s, ev) is None:
                    continue
                [job] = jobqueue.drain(s, limit=1) or [None]
                if job is not None and job.status == "done" and not job.result_json.get("duplicate"):
                    made += 1
                    if sender == QUIET[2]:
                        _make_quiet(s, sender)
            s.commit()
        finally:
            settings.LLM_PROVIDER = saved_provider
        return {"messages": made, "email": DEMO_EMAIL, "password": DEMO_PASSWORD}
    finally:
        s.close()


def _make_quiet(s, sender: str) -> None:
    """Send our reply (mock), then back-date the conversation by two days so the
    follow-up cadence (day 1) picks this lead up."""
    lead = s.scalar(select(Lead).where(Lead.sender_external_id == sender))
    for d in lead.drafts:
        if d.status == "Pending" and d.type == "customer_reply":
            send_draft(s, d, actor="demo")
    s.flush()
    for m in s.scalars(select(Message).where(Message.lead_id == lead.id)):
        m.created_at = utcnow() - timedelta(days=2)
    lead.last_customer_message_at = utcnow() - timedelta(days=2)
    s.flush()
    run_follow_ups(s)


def check_ai() -> None:
    from . import llm
    st = llm.status()
    print(("AI ON: " if st["on"] else "AI OFF: ") + st["detail"])
    if not st["on"] and settings.LLM_PROVIDER.lower() in ("auto", "ollama"):
        print(f"  To turn AI on: install Ollama (https://ollama.com), run `ollama pull {settings.OLLAMA_MODEL}`, "
              "keep Ollama open, then refresh the dashboard (it re-checks every minute).")


if __name__ == "__main__":
    if "--check-ai" in sys.argv:
        check_ai()
        raise SystemExit(0)
    out = seed(reset="--reset" in sys.argv, use_ai="--ai" in sys.argv)
    print(f"Demo ready: {out['messages']} new customer messages. "
          f"Log in at http://localhost:8000 with {out['email']} / {out['password']}")
