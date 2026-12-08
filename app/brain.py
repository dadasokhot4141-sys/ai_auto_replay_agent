"""The AI brain's decision parts: the intent check, the sales score and the workflow trace.

Intent check: an LLM (Ollama by default) labels each message as one of INTENTS. Keyword rules
run first and always win for complaints and refunds, so a model mistake can never send an angry
customer an automatic reply. When the LLM is off or fails, the rules decide on their own.

Sales score: 0-100 from what the customer has asked over the whole conversation, turned into
hot / warm / cold with the reasons shown to the owner.
"""
import json
import re

from sqlalchemy.orm import Session

from . import llm
from .sales import BUY_PATTERNS, INTEREST_PATTERNS

INTENTS = ("question", "price", "buy", "complaint", "refund", "chitchat", "unknown")
HANDOFF_INTENTS = ("complaint", "refund", "unknown")
INTENT_LABEL = {"question": "Question", "price": "Price", "buy": "Buy", "complaint": "Complaint",
                "refund": "Refund", "chitchat": "Chit-chat", "unknown": "Unknown"}

REFUND_RE = re.compile(r"\b(refund|money back|return (it|this|the)|cancel (my|the) order|chargeback|replace(ment)?)\b")
COMPLAINT_RE = re.compile(
    r"\b(complain\w*|broken|damaged|worst|terrible|horrible|awful|angry|cheat\w*|fraud|scam|rude|stale|"
    r"spoil\w*|rotten|disappointed|not happy|unhappy|never again|wrong (item|order|cake|product)|"
    r"missing|late delivery|still not (arrived|delivered)|made (me|us|him|her|them) sick|food poisoning)\b")
CHITCHAT_RE = re.compile(
    r"^\W*(hi+|hello+|hey+|hii+|namaste|good (morning|afternoon|evening|night)|thanks?( you)?( so much)?|"
    r"thank u|thx|ty|ok(ay)?|cool|great|nice|awesome|bye|see you|👍|🙏|❤️|😊)(\s+(there|team|guys|again))?\W*$")
QUESTION_RE = re.compile(
    r"(\?|^\s*(what|when|where|which|who|why|how|do|does|did|is|are|can|could|will|would|should|any|tell me|"
    r"i need|i'm looking|looking for|need)\b)")


def rule_intent(text: str) -> str:
    t = (text or "").lower().strip()
    if not t:
        return "unknown"
    if REFUND_RE.search(t):
        return "refund"
    if COMPLAINT_RE.search(t):
        return "complaint"
    if any(re.search(p, t) for p in BUY_PATTERNS):
        return "buy"
    if any(re.search(p, t) for p in INTEREST_PATTERNS):
        return "price"
    if CHITCHAT_RE.search(t):
        return "chitchat"
    if QUESTION_RE.search(t):
        return "question"
    return "unknown"


CLASSIFY_PROMPT = (
    "You label one customer message sent to a small business on WhatsApp or Instagram.\n"
    "Labels:\n"
    "question = asks about the business (hours, delivery, products, policies)\n"
    "price = asks what something costs or whether it is available\n"
    "buy = wants to order, book or pay now\n"
    "complaint = unhappy about a product, order or service\n"
    "refund = wants money back, a return, a replacement or a cancellation\n"
    "chitchat = greeting, thanks or small talk with no request\n"
    "unknown = anything else\n"
    'Reply with JSON only: {"intent": "<label>", "confidence": <0 to 1>}'
)


def classify_intent(text: str, db: Session | None = None, use_llm: bool = True) -> dict:
    """{"intent", "confidence", "source": "llm"|"rules"}. Rules win for complaints and refunds."""
    rule = rule_intent(text)
    result = {"intent": rule, "confidence": 0.7 if rule != "unknown" else 0.3, "source": "rules"}
    if rule in ("complaint", "refund") or not use_llm or not llm.available():
        return result
    out = llm.generate(CLASSIFY_PROMPT, text, db=db, max_tokens=40, temperature=0.0, json_mode=True)
    data = _parse(out)
    if not isinstance(data, dict):
        return result
    label = str(data.get("intent", "")).strip().lower().replace("-", "").replace(" ", "")
    try:
        conf = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0.0
    if label not in INTENTS or conf < 0.5:
        return result
    # A "buy" the rules saw stays buy unless the model is sure it is a complaint or refund.
    if rule == "buy" and label not in ("complaint", "refund") and conf < 0.9:
        label = "buy"
    return {"intent": label, "confidence": round(conf, 2), "source": "llm"}


def _parse(text: str | None):
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


# ---------------- sales score ----------------
HOT, WARM = 60, 30


def score_lead(lead, now=None) -> tuple[int, str, list[str]]:
    """Score a lead 0-100 from the intents of its messages, its stage, interest, recency and source."""
    from .models import utcnow
    now = now or utcnow()
    intents = [m.intent for m in lead.messages if m.direction == "in" and m.intent]
    if lead.last_intent and not intents:
        intents = [lead.last_intent]
    pts, why = 0, []
    if "buy" in intents or lead.buying_signal:
        pts += 50
        why.append("+50 wants to order")
    elif "price" in intents:
        pts += 25
        why.append("+25 asked about price")
    elif "question" in intents:
        pts += 5
        why.append("+5 asked a question")
    if lead.interest:
        pts += 15
        why.append(f"+15 interested in {lead.interest}")
    if lead.stage == "Interested":
        pts += 10
        why.append("+10 stage Interested")
    n_in = sum(1 for m in lead.messages if m.direction == "in")
    if n_in >= 2:
        pts += 10 if n_in >= 3 else 5
        why.append(f"+{10 if n_in >= 3 else 5} {n_in} messages")
    if lead.last_customer_message_at:
        age_h = (now - lead.last_customer_message_at).total_seconds() / 3600
        if age_h <= 24:
            pts += 10
            why.append("+10 active in the last 24h")
        elif age_h <= 72:
            pts += 5
            why.append("+5 active in the last 3 days")
        elif age_h > 24 * 7:
            pts -= 10
            why.append("-10 quiet for over a week")
    if lead.source == "ad":
        pts += 5
        why.append("+5 came from an ad")
    if intents and intents[-1] in ("complaint", "refund"):
        pts -= 20
        why.append("-20 open complaint")
    if lead.stage == "Won":
        pts, why = 100, ["Won"]
    if lead.stage == "Lost":
        pts, why = 0, ["Lost"]
    pts = max(0, min(100, pts))
    temp = "hot" if pts >= HOT else "warm" if pts >= WARM else "cold"
    return pts, temp, why


def rescore(lead) -> None:
    lead.score, lead.temperature, lead.score_reasons_json = score_lead(lead)


# ---------------- workflow trace ----------------
# Node letters match the message-flow diagram (customer-agent-diagrams/1-message-flow.mmd).
NODES = {
    "A": "Customer message", "B": "Webhook gateway", "C": "Message queue + worker",
    "D": "CRM", "E": "AI intent check", "F": "Search FAQs + products", "G": "Fetch product + price",
    "H": "Hand off to human", "I": "Answer found?", "J": "LLM writes reply", "K": "Approval policy",
    "L": "Owner review queue", "M": "WhatsApp 24-hour window", "N": "Send via Meta API",
    "O": "Send approved template", "P": "Update lead stage + analytics", "Q": "Follow-up scheduler",
    "Z": "Discard draft",
}


def step(trace: list, node: str, detail: str = "") -> list:
    trace.append({"node": node, "step": NODES.get(node, node), "detail": detail})
    return trace
