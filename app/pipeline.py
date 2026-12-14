"""Draft pipeline: FAQ- and product-grounded customer replies, sales nudges, follow-ups
and human handoffs. Every draft is saved as Pending. See CLAUDE.md section 6."""
import re

from sqlalchemy.orm import Session

from . import llm
from .brain import INTENT_LABEL, classify_intent, rescore, step
from .faq_match import match_faqs
from .models import Draft, Lead, Message
from .policy import decide as policy_decide
from .notify import alert_owner
from .profile import get_profile, validate_profile
from .sales import clean_products, closing_line, detect_intent, follow_up_text, match_products, product_sources
from .rules import CHANNEL_LIMITS, detect_sensitive, first_name, topics_covered, trim

HOLDING_TEXT = "Thanks for your message! A team member will get back to you shortly."

CHANNEL_STYLE = {
    "whatsapp": "Write a short, warm, casual WhatsApp message of 1 to 3 sentences. Emoji OK sparingly.",
    "messenger": "Write a short, casual Messenger reply of 1 to 3 sentences.",
    "instagram_dm": "Write a friendly, short Instagram DM.",
    "instagram_comment": ("Write a very short public comment reply. No personal or order details. "
                          "Invite them to DM for details."),
    "manual": "Write a short, friendly message.",
}


class ValidationFailed(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


NUM_RE = re.compile(r"\d[\d,.]*")
LINK_RE = re.compile(r"(https?://\S+|www\.\S+)", re.I)


def usable(text: str | None, sources_text: str, limit: int) -> bool:
    if not text or len(text) > limit:
        return False
    src_nums = {n.strip(".,") for n in NUM_RE.findall(sources_text)}
    if any(n.strip(".,") not in src_nums for n in NUM_RE.findall(text)):
        return False
    src_links = set(LINK_RE.findall(sources_text))
    if any(link not in src_links for link in LINK_RE.findall(text)):
        return False
    return True


def template_reply(name: str | None, faqs: list, limit: int, comment: bool = False, closing: str = "") -> str:
    if comment:
        base = faqs[0].answer if faqs else ""
        return trim(f"{base} DM us for more details!", limit)
    answers = " ".join(f.answer.strip() for f in faqs[:2])
    return trim(f"Hi {first_name(name)}! {answers} {closing or 'Anything else I can help with?'}", limit)


def with_closing(text: str, closing: str, limit: int) -> str:
    """Append the sales nudge to an AI reply unless it is already there or would not fit."""
    if not closing or closing in text or len(text) + 1 + len(closing) > limit:
        return text
    return f"{text} {closing}"


def mark_interest(db: Session, lead: Lead, intent: str, products: list[dict]) -> None:
    """Record what the customer wants and flag ready-to-buy customers as hot leads."""
    if products and intent != "none":
        lead.interest = str(products[0].get("name"))[:200]
    if intent in ("buy", "interest") and lead.stage in ("New", "Contacted") and (intent == "buy" or products):
        lead.stage = "Interested"
    if intent == "buy" and not lead.buying_signal:
        lead.buying_signal = True
        alert_owner(db, f"Hot lead: {lead.name or lead.sender_external_id} wants to buy",
                    f"Interested in: {lead.interest or 'not sure yet'}. Open the inbox to help close the sale.")


def _sources_block(faqs: list) -> str:
    return "\n".join(f"{i}. Q: {f.question}\n   A: {f.answer}" for i, f in enumerate(faqs, 1))


def make_draft(db: Session, lead: Lead, task: str, brief: str, channel: str,
               reply_to_message_id: int | None = None, trace: list | None = None,
               intent_info: dict | None = None) -> list[Draft]:
    """Follow the message-flow diagram from the AI intent check (E) to the approval policy (K).
    `trace` carries the steps already taken (gateway, queue, CRM) so each draft shows its path."""
    profile = get_profile(db)
    errors = {}
    if task not in ("customer_reply", "follow_up", "handoff"):
        errors["task"] = "Unknown task"
    if channel not in CHANNEL_LIMITS and channel != "manual":
        errors["channel"] = "Unknown channel"
    if task != "follow_up" and not (brief or "").strip():
        errors["brief"] = "Brief is empty"
    errors.update(validate_profile(profile))
    if errors:
        raise ValidationFailed(errors)

    trace = list(trace or [])
    limit = CHANNEL_LIMITS.get(channel, 600)
    topics = profile.sensitive_topics_json or []

    if task == "handoff":
        step(trace, "H", "owner asked for a handoff note")
        return _handoff(db, lead, brief, channel, set(), [], reply_to_message_id, holding=False, trace=trace)

    if task == "follow_up":
        return _follow_up(db, lead, brief, channel, limit, topics, reply_to_message_id, trace)

    # ---- E: AI intent check ----
    info = intent_info or classify_intent(brief, db, use_llm=profile.llm_enabled)
    intent = info["intent"]
    sens = detect_sensitive(brief, topics)
    matched = match_faqs(brief, profile.faqs)
    faqs = [f for f, _ in matched]
    products = match_products(brief, clean_products(profile.products_json))
    note = f"{INTENT_LABEL[intent]} ({info['source']}, confidence {info['confidence']})"
    if intent == "unknown" and (faqs or products):
        intent = "question"
        note += ", treated as Question because it matches your FAQs or products"
    step(trace, "E", note)
    lead.last_intent = intent
    _tag_message(db, reply_to_message_id, intent)

    # ---- complaint / refund / unknown: H, unless an FAQ answers a policy question ----
    if intent in ("complaint", "refund"):
        sens = sens | {intent}
    if intent == "unknown":
        step(trace, "H", "no FAQ or product matches this message")
        return _finish_handoff(db, lead, brief, channel, sens, [], reply_to_message_id, trace, intent)

    # ---- chit-chat: a friendly greeting, no facts needed ----
    if intent == "chitchat" and not sens:
        step(trace, "J", "greeting (no facts needed)")
        text = trim(f"Hi {first_name(lead.name)}! 👋 This is {profile.customer_agent_name} from {profile.name}. "
                    "How can I help you today?", limit)
        if channel == "instagram_comment":
            text = trim(f"Thank you! 😊 DM us anytime, {profile.customer_agent_name} from {profile.name} is happy to help.", limit)
        return _save(db, lead, "customer_reply", brief, channel, text, [], "rule", True, reply_to_message_id,
                     trace, intent, profile)

    sales_intent = {"buy": "buy", "price": "interest"}.get(intent, "none")
    if intent in ("price", "buy"):
        # ---- G: fetch product + price, mark the lead ----
        mark_interest(db, lead, sales_intent, products)
        step(trace, "G", (f"product: {products[0].get('name')}" if products else "no product named")
             + ("; HOT lead, owner alerted" if lead.buying_signal and intent == "buy" else
                "; lead marked Interested" if lead.stage == "Interested" else ""))
    else:
        # ---- F: search FAQs + products ----
        mark_interest(db, lead, sales_intent, products)
        step(trace, "F", f"{len(faqs)} FAQ match(es)" + (f", product {products[0].get('name')}" if products else ""))
    if products:
        # Prefer the product list for prices, unless a price FAQ is about this same product.
        others = [p for p in clean_products(profile.products_json) if p not in products]

        def about_product(f):
            return bool(match_products(f"{f.question} {f.answer}", products[:1], min_hit=1.0))

        def about_other(f):
            return not about_product(f) and bool(match_products(f.question, others, min_hit=1.0))
        faqs = [f for f in faqs if ("price" not in (f.tags or "") or about_product(f)) and not about_other(f)]
        if not any("price" in (f.tags or "") for f in faqs):
            faqs = faqs[:1] + product_sources(products)

    # ---- I: answer found in business data? ----
    if not faqs or not topics_covered(sens, [{"tags": f.tags} for f in faqs]):
        step(trace, "I", "No: " + ("sensitive topic not covered by an FAQ" if faqs else "nothing in your FAQs or products"))
        step(trace, "H", "holding reply drafted, owner alerted")
        return _finish_handoff(db, lead, brief, channel, sens, faqs, reply_to_message_id, trace, intent)
    step(trace, "I", "Yes: " + ", ".join(f.question for f in faqs[:3]))

    # ---- J: LLM writes the reply (template fallback) ----
    comment = channel == "instagram_comment"
    closing = "" if (comment or sens) else closing_line(profile.order_link, sales_intent)
    sources_text = _sources_block(faqs) + (f"\nORDER LINK: {profile.order_link}" if profile.order_link else "")
    gen_by, text = "template", None
    if profile.llm_enabled:
        system = (f"You are {profile.customer_agent_name}, replying to customers for {profile.name}. "
                  f"Brand voice: {profile.tone}.\n"
                  + (f"About the business: {profile.description}\n" if profile.description else "")
                  + "Answer the customer using ONLY the facts in SOURCES. If SOURCES do not answer "
                  "something, say a team member will follow up. Never invent prices, policies, dates, "
                  f"stock or links. {CHANNEL_STYLE.get(channel, '')}\n"
                  "Reply with the message text only, no preamble.\nSOURCES:\n" + sources_text)
        out = llm.generate(system, brief, db=db, max_tokens=200)
        if usable(out, sources_text + " " + (lead.name or ""), limit):
            text, gen_by = with_closing(out.strip().strip('"'), closing, limit), "llm"
    if text is None:
        text = template_reply(lead.name, faqs, limit, comment=comment, closing=closing)
    step(trace, "J", ("written by the AI in your brand voice" if gen_by == "llm" else "FAQ template (AI off or its answer failed the fact check)")
         + (" + order link" if closing and closing in text else ""))
    sources = [{"faq_id": f.id, "question": f.question,
                "score": next((sc for ff, sc in matched if ff is f), None)} for f in faqs]
    return _save(db, lead, "customer_reply", brief, channel, text, sources, gen_by, not sens,
                 reply_to_message_id, trace, intent, profile)


def _tag_message(db: Session, message_id: int | None, intent: str) -> None:
    if message_id:
        m = db.get(Message, message_id)
        if m is not None:
            m.intent = intent


def _save(db, lead, type_, brief, channel, text, sources, gen_by, auto_eligible, reply_to, trace,
          intent, profile) -> list[Draft]:
    d = Draft(lead=lead, type=type_, brief=brief, channel=channel, text=text, sources_json=sources,
              generated_by=gen_by, auto_eligible=auto_eligible, reply_to_message_id=reply_to, intent=intent)
    d.trace_json = with_policy(trace, profile, d)
    db.add(d)
    db.flush()
    _rescore_and_alert(db, lead)
    return [d]


def _rescore_and_alert(db: Session, lead: Lead) -> None:
    """Re-score; alert the owner once when a lead turns hot (a buy intent already alerted)."""
    was = lead.temperature
    rescore(lead)
    if lead.temperature == "hot" and was != "hot" and not lead.buying_signal:
        alert_owner(db, f"Hot lead: {lead.name or lead.sender_external_id} (score {lead.score})",
                    f"Asked about {lead.interest or 'your products'}. Reply fast to close the sale.")


def with_policy(trace: list, profile, d: Draft) -> list:
    """Append the approval-policy step (K, and L when the owner must review)."""
    auto, reason = policy_decide(profile, d)
    t = list(trace)
    step(t, "K", ("auto-send: " if auto else "needs review: ") + reason)
    if not auto and d.type != "handoff":
        step(t, "L", "waiting in your review queue")
    return t


def _finish_handoff(db, lead, brief, channel, sens, faqs, reply_to, trace, intent) -> list[Draft]:
    drafts = _handoff(db, lead, brief, channel, sens, faqs, reply_to, holding=True, trace=trace, intent=intent)
    _rescore_and_alert(db, lead)
    return drafts


def _follow_up(db, lead, brief, channel, limit, topics, reply_to, trace) -> list[Draft]:
    profile = get_profile(db)
    step(trace, "Q", f"follow-up {lead.follow_up_count + 1} of 3, no reply since our last message")
    last_in = next((m.text for m in reversed(lead.messages) if m.direction == "in"), "")
    sens = detect_sensitive(f"{brief} {last_in}", topics)
    if sens:
        step(trace, "H", "sensitive topic in the conversation")
        return _handoff(db, lead, brief or last_in, channel, sens, [], reply_to, holding=False, trace=trace)
    matched = match_faqs(last_in, profile.faqs) if last_in else []
    if lead.interest:
        topic = f"the {lead.interest.lower()}"
    else:
        topic = matched[0][0].question.rstrip("?").lower() if matched else "your enquiry"
    base = trim(follow_up_text(first_name(lead.name), topic, lead.follow_up_count, profile.order_link), limit)
    text, gen_by = base, "rule"
    if profile.llm_enabled:
        prods = match_products(lead.interest, clean_products(profile.products_json)) if lead.interest else []
        facts = "\n".join(f.answer for f in product_sources(prods))
        sources_text = f"DRAFT: {base}\n{facts}" + (f"\nORDER LINK: {profile.order_link}" if profile.order_link else "")
        out = llm.generate(
            f"You are {profile.customer_agent_name} from {profile.name}. Brand voice: {profile.tone}. "
            "Rewrite DRAFT as a short, friendly follow-up to a customer who went quiet. Keep its meaning, "
            "do not add facts, prices or links that are not in SOURCES. Message text only.\n"
            f"SOURCES:\n{sources_text}", f"Customer's last message: {last_in}", db=db, max_tokens=120)
        if usable(out, sources_text + " " + (lead.name or ""), limit):
            text, gen_by = out.strip().strip('"'), "llm"
    step(trace, "J", "follow-up written by the AI" if gen_by == "llm" else "follow-up template")
    d = Draft(lead=lead, type="follow_up", brief=brief or "Standard check-in", channel=channel,
              text=text, generated_by=gen_by, auto_eligible=True, intent="follow_up")
    t = list(trace)
    step(t, "K", "auto-send: auto follow-ups are ON" if profile.auto_follow_up_enabled
         else "needs review: auto follow-ups are OFF")
    if not profile.auto_follow_up_enabled:
        step(t, "L", "waiting in your review queue")
    d.trace_json = t
    db.add(d)
    db.flush()
    return [d]


def _handoff(db, lead, brief, channel, sens, closest, reply_to, holding: bool, trace: list | None = None,
             intent: str = "") -> list[Draft]:
    note = (f"HANDOFF: {lead.name or lead.sender_external_id} on {channel} asked: \"{brief}\".\n"
            f"Sensitive topics: {', '.join(sorted(sens)) or 'none'}.\n"
            f"Closest FAQs: {', '.join(f.question for f in closest) or 'none'}.\n"
            "Please investigate and reply personally.")
    lead.needs_human = True
    profile = get_profile(db)
    trace = list(trace or [])
    drafts = [Draft(lead=lead, type="handoff", brief=brief, channel=channel, text=note,
                    generated_by="rule", auto_eligible=False, reply_to_message_id=reply_to, intent=intent,
                    sources_json=[{"faq_id": f.id, "question": f.question} for f in closest])]
    if holding:
        drafts.append(Draft(lead=lead, type="customer_reply", brief=brief, channel=channel,
                            text=trim(HOLDING_TEXT, CHANNEL_LIMITS.get(channel, 600)), intent=intent,
                            generated_by="rule", auto_eligible=True, reply_to_message_id=reply_to))
    for d in drafts:
        d.trace_json = with_policy(trace, profile, d)
    db.add_all(drafts)
    db.flush()
    alert_owner(db, f"Lead needs a human: {lead.name or lead.sender_external_id}", note)
    return drafts
