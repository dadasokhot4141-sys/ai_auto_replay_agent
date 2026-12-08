"""Send approved drafts through the official Meta APIs (or log them when MOCK_SEND=true)."""
import logging
import time
import uuid
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from .audit import audit
from .brain import rescore, step
from .config import settings
from .models import Draft, Message, utcnow
from .rules import within_whatsapp_window
from .security import get_token

log = logging.getLogger("sender")


class SendBlocked(Exception):
    pass


def graph_url(path: str) -> str:
    return f"https://graph.facebook.com/{settings.GRAPH_API_VERSION}/{path.lstrip('/')}"


def post_with_retry(url: str, token: str, payload: dict, tries: int = 3,
                    client: httpx.Client | None = None) -> dict:
    c = client or httpx.Client(timeout=20.0)
    delay = 1.0
    for attempt in range(tries):
        r = c.post(url, json=payload, headers={"Authorization": f"Bearer {token}"})
        if r.status_code < 300:
            return r.json()
        if r.status_code in (429, 500, 502, 503, 504) and attempt < tries - 1:
            time.sleep(delay)
            delay *= 2
            continue
        raise RuntimeError(f"Meta API {r.status_code}: {r.text[:300]}")
    raise RuntimeError("unreachable")


def build_request(db: Session, draft: Draft, template: str | None = None) -> tuple[str, str, dict]:
    lead = draft.lead
    to = lead.sender_external_id
    if draft.channel == "whatsapp":
        token, pid = get_token(db, "WHATSAPP_ACCESS_TOKEN"), get_token(db, "WHATSAPP_PHONE_NUMBER_ID")
        last = lead.last_customer_message_at
        last = last.replace(tzinfo=timezone.utc) if last and last.tzinfo is None else last
        from .profile import get_profile
        profile = get_profile(db)
        lang = getattr(profile, "whatsapp_template_lang", "") or "en"
        if not template and not within_whatsapp_window(last):
            # Diagram M -> O: the 24-hour window has closed, use the owner's approved template.
            template = getattr(profile, "whatsapp_template", "") or None
            if not template:
                raise SendBlocked("Outside WhatsApp's 24-hour window: send an approved template instead "
                                  "(set its name under Business profile > WhatsApp template).")
        if template:
            payload = {"messaging_product": "whatsapp", "to": to, "type": "template",
                       "template": {"name": template, "language": {"code": lang}}}
        else:
            payload = {"messaging_product": "whatsapp", "to": to, "type": "text",
                       "text": {"body": draft.text}}
        return graph_url(f"{pid}/messages"), token, payload
    if draft.channel == "messenger":
        return (graph_url(f"{get_token(db, 'META_PAGE_ID')}/messages"), get_token(db, "META_PAGE_ACCESS_TOKEN"),
                {"recipient": {"id": to}, "messaging_type": "RESPONSE", "message": {"text": draft.text}})
    if draft.channel == "instagram_comment":
        src = db.get(Message, draft.reply_to_message_id) if draft.reply_to_message_id else None
        if not src or not src.platform_message_id:
            raise SendBlocked("No comment to reply to.")
        token = get_token(db, "INSTAGRAM_ACCESS_TOKEN") or get_token(db, "META_PAGE_ACCESS_TOKEN")
        return graph_url(f"{src.platform_message_id}/replies"), token, {"message": draft.text}
    if draft.channel == "instagram_dm":
        token = get_token(db, "INSTAGRAM_ACCESS_TOKEN") or get_token(db, "META_PAGE_ACCESS_TOKEN")
        return (graph_url(f"{get_token(db, 'META_PAGE_ID')}/messages"), token,
                {"recipient": {"id": to}, "message": {"text": draft.text}})
    raise SendBlocked("Manual lead: copy the text and send it yourself, then mark as sent.")


def send_draft(db: Session, draft: Draft, actor: str, template: str | None = None,
               client: httpx.Client | None = None) -> Draft:
    if draft.type == "handoff":
        raise SendBlocked("Handoff notes are internal and are never sent to the customer.")
    if draft.status not in ("Pending", "Approved", "Failed"):
        raise SendBlocked(f"Draft is {draft.status}.")
    url, token, payload = build_request(db, draft, template)
    t = list(draft.trace_json or [])
    if draft.channel == "whatsapp":
        step(t, "M", "No, window closed" if payload.get("type") == "template" else "Yes, within 24 hours")
    try:
        if settings.MOCK_SEND or not token:
            log.info("MOCK SEND %s %s", url, payload)
            result = {"mock": True, "message_id": f"mock-{uuid.uuid4().hex[:12]}"}
        else:
            result = post_with_retry(url, token, payload, client=client)
    except Exception as e:  # noqa: BLE001
        draft.status, draft.error = "Failed", str(e)
        draft.trace_json = step(t, "N", f"failed: {e}"[:200])
        audit(db, actor, "send_failed", "draft", draft.id, error=str(e))
        db.flush()
        return draft
    mid = (result.get("message_id") or result.get("id")
           or (result.get("messages") or [{}])[0].get("id") or "")
    draft.status, draft.sent_message_id, draft.error = "Sent", mid, None
    draft.reviewer = draft.reviewer or actor
    draft.reviewed_at = draft.reviewed_at or utcnow()
    lead = draft.lead
    db.add(Message(lead=lead, direction="out", platform=lead.platform, text=draft.text,
                   kind="comment" if draft.channel == "instagram_comment" else "dm",
                   platform_message_id=None, raw_json={"request": payload, "result": result}))
    if lead.stage == "New":
        lead.stage = "Contacted"
    if draft.type == "follow_up":
        lead.follow_up_count += 1
    if payload.get("type") == "template":
        step(t, "O", f"template '{payload['template']['name']}'" + (" (mock)" if result.get("mock") else ""))
    else:
        step(t, "N", ("mock send (test mode)" if result.get("mock") else f"sent, id {mid}") + f" by {actor}")
    rescore(lead)
    step(t, "P", f"stage {lead.stage}, score {lead.score} ({lead.temperature})")
    if draft.type in ("customer_reply", "follow_up") and lead.stage not in ("Won", "Lost") and lead.follow_up_count < 3:
        from .sales import FOLLOW_UP_DAYS
        step(t, "Q", f"next follow-up in {FOLLOW_UP_DAYS[min(lead.follow_up_count, 2)]} day(s) if no reply")
    draft.trace_json = t
    audit(db, actor, "send", "draft", draft.id, channel=draft.channel, mock=bool(result.get("mock")))
    db.flush()
    return draft


def sent_at() -> datetime:
    return datetime.now(timezone.utc)
