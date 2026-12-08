"""Chat with the reply agent. The owner asks in plain words; anything the agent drafts
lands in the review queue for approval."""
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import llm
from .followups import run_follow_ups
from .models import ChatMessage, Lead
from .profile import get_profile
from .reports import summary

HELP = ("I can tell you today's numbers, list hot leads, show who needs you, or draft follow-ups. "
        "Try: \"today's sales\", \"hot leads\", \"who needs me?\" or \"run follow-ups\".")


def handle(db: Session, text: str) -> ChatMessage:
    profile = get_profile(db)
    db.add(ChatMessage(role="owner", text=text))
    t = text.lower()

    if re.search(r"\b(hot|interested|ready to buy|buyers?)\b", t):
        hot = db.scalars(select(Lead).where(Lead.stage.not_in(["Won", "Lost"]),
                                            (Lead.buying_signal.is_(True)) | (Lead.stage == "Interested"))
                         .order_by(Lead.updated_at.desc()).limit(10)).all()
        reply = ("Hot leads: " + "; ".join(f"{l.name or l.sender_external_id} ({l.platform}"
                                           + (f", wants {l.interest}" if l.interest else "") + ")" for l in hot)
                 + ". Open each one in the inbox to close the sale.") if hot else \
            "No hot leads right now. I'll alert you as soon as someone wants to buy."
    elif re.search(r"follow[ -]?up", t):
        n = run_follow_ups(db)
        reply = f"I drafted {n} follow-up message(s). They're in the review queue for your approval."
    elif re.search(r"\b(need[s]? me|needs? (a )?human|handoff|escalat)", t):
        rows = db.scalars(select(Lead).where(Lead.needs_human.is_(True)).limit(10)).all()
        reply = ("These customers need you personally: " + ", ".join(l.name or l.sender_external_id for l in rows)
                 + ".") if rows else "Nobody needs you personally right now."
    elif re.search(r"\b(sales|leads?|report|today|how many|stats|numbers|revenue)\b", t):
        s = summary(db, days=1)
        reply = (f"Last 24 hours: {s['messages_today']} customer messages, {s['new_leads_today']} new leads. "
                 "Pipeline: " + ", ".join(f"{k} {v}" for k, v in s["stages"].items()) +
                 f". {s['pending_drafts']} replies waiting for your approval, "
                 f"{s['needs_human']} leads need you personally.")
    else:
        out = llm.generate(
            f"You are {profile.customer_agent_name}, the AI reply agent of {profile.name}. You answer "
            "customers on WhatsApp, Instagram and Messenger, follow up with leads and help close sales. "
            "Answer the owner briefly. Do not claim to have done anything.",
            text, db=db, max_tokens=250, temperature=0.5)
        reply = out or HELP
    msg = ChatMessage(role="customer", text=reply)
    db.add(msg)
    db.commit()
    return msg
