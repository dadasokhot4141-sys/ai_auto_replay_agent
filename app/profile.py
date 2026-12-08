import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .llm import embed
from .models import FAQ, BusinessProfile

SAMPLE = Path(__file__).with_name("sample_profile.json")


def get_profile(db: Session) -> BusinessProfile:
    p = db.scalar(select(BusinessProfile).order_by(BusinessProfile.id))
    if p is None:
        p = BusinessProfile()
        db.add(p)
        db.flush()
    return p


def validate_profile(p: BusinessProfile) -> dict[str, str]:
    errors = {}
    if not p.name.strip():
        errors["name"] = "Add your business name"
    if not p.tone.strip():
        errors["tone"] = "Describe your brand tone"
    if not p.timezone.strip():
        errors["timezone"] = "Set your timezone"
    if not any(v for v in (p.hours_json or {}).values()):
        errors["hours"] = "Set business hours"
    if not [f for f in p.faqs if f.active]:
        errors["faqs"] = "Add at least one FAQ"
    return errors


def refresh_embedding(faq: FAQ) -> None:
    faq.embedding = embed(f"{faq.question}\n{faq.answer}")


def load_sample(db: Session) -> BusinessProfile:
    data = json.loads(SAMPLE.read_text())
    p = get_profile(db)
    p.name, p.description, p.tone = data["name"], data["description"], data["tone"]
    p.timezone, p.hours_json, p.products_json = data["timezone"], data["hours"], data["products"]
    p.sensitive_topics_json = data["sensitive_topics"]
    p.order_link = data.get("order_link", "")
    p.audience = data.get("audience", "Local families and office teams")
    p.outside_hours_message = "Thanks for reaching out! We're closed right now and will reply when we open."
    if not p.faqs:
        for f in data["faqs"]:
            faq = FAQ(question=f["question"], answer=f["answer"], tags=f["tags"])
            refresh_embedding(faq)
            p.faqs.append(faq)
    db.flush()
    return p
