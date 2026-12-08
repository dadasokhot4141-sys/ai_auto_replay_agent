"""Webhook verification, normalization and processing of inbound customer messages."""
import hashlib
import hmac
import logging
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .audit import audit
from .models import Draft, Lead, Message, utcnow
from .pipeline import ValidationFailed, make_draft, with_policy
from .policy import decide as policy_decide
from .profile import get_profile
from .rules import channel_key, detect_sensitive, is_open
from .sender import SendBlocked, send_draft

log = logging.getLogger("inbound")


@dataclass
class InboundEvent:
    platform: str          # instagram | messenger | whatsapp
    kind: str              # dm | comment
    sender_id: str
    sender_name: str | None
    text: str
    platform_message_id: str
    post_id: str | None = None
    source: str = "organic"  # "ad" when the message came from a click-to-WhatsApp ad
    raw: dict = field(default_factory=dict)
    via: str = "webhook"  # webhook | simulator | demo


def verify_signature(raw_body: bytes, header: str | None, app_secret: str) -> bool:
    if not header or not header.startswith("sha256=") or not app_secret:
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def normalize(payload: dict, own_ids: set[str] | None = None) -> list[InboundEvent]:
    own_ids = own_ids or set()
    events: list[InboundEvent] = []
    obj = payload.get("object")
    for entry in payload.get("entry", []):
        if obj in ("page", "instagram"):
            platform = "messenger" if obj == "page" else "instagram"
            for m in entry.get("messaging", []):
                msg = m.get("message") or {}
                sender = (m.get("sender") or {}).get("id", "")
                if not msg.get("text") or msg.get("is_echo") or sender in own_ids or sender == entry.get("id"):
                    continue
                events.append(InboundEvent(platform, "dm", sender, None, msg["text"], msg["mid"], raw=m,
                                           source="ad" if m.get("referral") else "organic"))
            for ch in entry.get("changes", []):
                if ch.get("field") == "comments":
                    v = ch.get("value", {})
                    frm = v.get("from") or {}
                    if frm.get("id") in own_ids or frm.get("id") == entry.get("id"):
                        continue
                    events.append(InboundEvent("instagram", "comment", frm.get("id", ""), frm.get("username"),
                                               v.get("text", ""), v["id"],
                                               post_id=(v.get("media") or {}).get("id"), raw=v))
        elif obj == "whatsapp_business_account":
            for ch in entry.get("changes", []):
                v = ch.get("value", {})
                names = {c["wa_id"]: c.get("profile", {}).get("name") for c in v.get("contacts", [])}
                for msg in v.get("messages", []):
                    if msg.get("type") != "text":
                        continue
                    events.append(InboundEvent("whatsapp", "dm", msg["from"], names.get(msg["from"]),
                                               msg["text"]["body"], msg["id"], raw=msg,
                                               source="ad" if msg.get("referral") else "organic"))
    return events


CHANNEL_NAME = {"whatsapp": "WhatsApp", "instagram": "Instagram", "messenger": "Messenger"}


def process_inbound(db: Session, ev: InboundEvent, trace: list | None = None) -> Message | None:
    """CRM step, then the draft pipeline, then the approval policy (auto-send or review)."""
    if db.scalar(select(Message).where(Message.platform_message_id == ev.platform_message_id)):
        return None
    head = [{"node": "A", "step": "Customer message",
             "detail": f"{CHANNEL_NAME.get(ev.platform, ev.platform)} {'comment' if ev.kind == 'comment' else 'DM'}"
                       f" from {ev.sender_name or ev.sender_id}"},
            {"node": "B", "step": "Webhook gateway",
             "detail": {"webhook": "signature verified, normalized, deduped",
                        "simulator": "simulator (signature skipped), normalized, deduped",
                        "demo": "demo data, normalized, deduped"}.get(ev.via, ev.via)}]
    trace = head + list(trace or [{"node": "C", "step": "Message queue + worker", "detail": "processed inline"}])
    profile = get_profile(db)
    lead = db.scalar(select(Lead).where(Lead.business_id == profile.id, Lead.platform == ev.platform,
                                        Lead.sender_external_id == ev.sender_id))
    if lead is None:
        lead = Lead(business_id=profile.id, platform=ev.platform, sender_external_id=ev.sender_id,
                    name=ev.sender_name or "", stage="New", source=ev.source)
        db.add(lead)
    elif ev.sender_name and not lead.name:
        lead.name = ev.sender_name
    msg = Message(lead=lead, direction="in", platform=ev.platform, platform_message_id=ev.platform_message_id,
                  kind=ev.kind, comment_post_id=ev.post_id, text=ev.text, raw_json=ev.raw)
    db.add(msg)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return None
    new_lead = lead.id is None or len(lead.messages) <= 1
    lead.last_customer_message_at = utcnow()
    lead.follow_up_count = 0  # they replied: the follow-up cadence starts over
    audit(db, "system", "inbound", "message", msg.id, platform=ev.platform)
    trace.append({"node": "D", "step": "CRM",
                  "detail": ("new lead" if new_lead else f"existing lead, {len(lead.messages)} messages")
                            + f", stage {lead.stage}, follow-up cadence reset"})

    channel = channel_key(ev.platform, ev.kind)
    try:
        drafts = make_draft(db, lead, "customer_reply", ev.text, channel, reply_to_message_id=msg.id,
                            trace=trace)
    except ValidationFailed as e:
        log.warning("profile incomplete, no draft: %s", e)
        db.commit()
        return msg

    if msg.intent in ("complaint", "refund") or detect_sensitive(
            ev.text, [{"topic": "complaint", "keywords": ["complaint", "worst", "angry", "cheated"]}]):
        from .notify import alert_owner
        alert_owner(db, f"{'Refund request' if msg.intent == 'refund' else 'Complaint'} received",
                    f"{lead.name or lead.sender_external_id}: {ev.text}")

    # Outside hours: one extra holding message per lead per day, only if the owner wrote one.
    local = utcnow().replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(profile.timezone or "UTC"))
    if profile.outside_hours_message and profile.hours_json and not is_open(profile.hours_json, local):
        today = utcnow().date()
        already = any(d.brief == "outside-hours" and d.created_at and d.created_at.date() == today
                      for d in lead.drafts)
        if not already:
            d = Draft(lead=lead, type="customer_reply", brief="outside-hours", channel=channel,
                      text=profile.outside_hours_message, generated_by="rule", auto_eligible=True,
                      reply_to_message_id=msg.id, intent="chitchat")
            d.trace_json = with_policy(head + [{"node": "J", "step": "LLM writes reply",
                                                "detail": "your outside-hours message"}], profile, d)
            db.add(d)
            db.flush()
            drafts.insert(0, d)

    for d in drafts:
        auto, _ = policy_decide(profile, d)
        if auto and d.status == "Pending":
            try:
                send_draft(db, d, actor="auto-send")
            except SendBlocked as e:
                d.error = str(e)
    db.commit()
    return msg
