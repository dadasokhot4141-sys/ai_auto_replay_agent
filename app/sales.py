"""Selling: spot buying signals, ground replies in the product list, and nudge ready
customers toward an order. Pure functions, no I/O, so they are easy to test."""
import re
from types import SimpleNamespace

# Phrases that mean "I want to buy". Price questions count as interest, not yet as a buying signal.
BUY_PATTERNS = [
    r"\b(i\s*(?:'d| would)?\s*(?:want|wanna|like)\s+(?:to\s+)?(?:order|buy|book|get))\b",
    r"\b(place|confirm|book)\s+(an?\s+)?order\b", r"\bhow (do|can) i (order|buy|pay|book)\b",
    r"\b(can|could) i (order|buy|book|get)\b", r"\b(send|share)\s+(the\s+)?(payment|order|upi)\b",
    r"\bready to (order|buy|pay)\b", r"\b(i'?ll|i will) take\b", r"\bbook (it|one|two|\d+)\b",
]
INTEREST_PATTERNS = [r"\b(prices?|pricing|costs?|how much|rates?|charges?|available|availability|in stock)\b"]

STOP = {"the", "a", "an", "of", "and", "or", "to", "for", "in", "is", "kg", "g", "ml", "pcs", "with"}


def detect_intent(text: str) -> str:
    """'buy', 'interest' or 'none'."""
    t = (text or "").lower()
    if any(re.search(p, t) for p in BUY_PATTERNS):
        return "buy"
    if any(re.search(p, t) for p in INTEREST_PATTERNS):
        return "interest"
    return "none"


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", s.lower()) if len(w) > 2 and w not in STOP}


def clean_products(raw) -> list[dict]:
    """The saved product list, keeping only entries shaped like {"name": ..., "price": ...}.
    Anything else (a JSON object such as {"faqs": [...]} pasted into the Products box, plain
    strings, nulls) is ignored, so one bad entry cannot crash every reply."""
    if isinstance(raw, dict):
        raw = raw.get("products") if isinstance(raw.get("products"), list) else []
    if not isinstance(raw, list):
        return []
    return [p for p in raw if isinstance(p, dict) and str(p.get("name") or "").strip()]


def products_error(raw) -> str | None:
    """Why a value can't be saved as the product list, or None if it can."""
    if not isinstance(raw, list):
        return ('Products must be a list in square brackets, like [{"name": "Chocolate cake 1kg", '
                '"price": 900}]. FAQs go in the FAQ section, not here. Use [] for no products.')
    bad = [i + 1 for i, p in enumerate(raw) if not (isinstance(p, dict) and str(p.get("name") or "").strip())]
    if bad:
        return f'Product {bad[0]} needs a "name", like {{"name": "Chocolate cake 1kg", "price": 900}}.'
    return None


def match_products(text: str, products: list[dict], min_hit: float = 0.5) -> list[dict]:
    """Products whose name words appear in the message, best first. 'chocolate cake' matches
    'Chocolate cake 1kg'; 'cake' alone matches every cake."""
    words = _words(text)
    scored = []
    for p in clean_products(products):
        name = str(p.get("name") or "")
        nw = _words(name)
        if not nw:
            continue
        hit = len(nw & words) / len(nw)
        if hit >= min_hit:
            scored.append((hit, p))
    if not scored:
        return []
    best = max(h for h, _ in scored)
    return [p for h, p in scored if h == best]  # only the closest matches, e.g. one exact product


def product_fact(p: dict) -> str:
    name = str(p.get("name"))
    price = p.get("price")
    cur = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}.get(str(p.get("currency") or "INR").upper(), "")
    fact = f"{name} is {cur}{price:g}." if isinstance(price, (int, float)) else f"{name}: price on request."
    if p.get("notes"):
        fact += f" {str(p['notes']).rstrip('.')}."
    return fact


def product_sources(products: list[dict]) -> list:
    """FAQ-shaped sources so products can ground a reply exactly like FAQs do."""
    return [SimpleNamespace(id=None, question=f"Product: {p.get('name')}", answer=product_fact(p),
                            tags="price,product") for p in products[:2]]


def closing_line(order_link: str, intent: str) -> str:
    """The nudge toward a sale. Only uses the owner's own order link."""
    if intent == "buy":
        return (f"You can place your order here: {order_link}" if order_link
                else "Shall I note down your order? Just share the quantity and date.")
    if intent == "interest":
        return (f"Want to order? It's quick here: {order_link}" if order_link
                else "Would you like me to book one for you?")
    return ""


FOLLOW_UP_DAYS = [1, 3, 7]  # days after our last message with no reply, for follow-up 1, 2, 3


def follow_up_text(first: str, topic: str, n: int, order_link: str) -> str:
    if n == 0:
        return f"Hi {first}, just checking in about {topic}. Happy to help if you have any questions!"
    if n == 1:
        cta = f" You can order here anytime: {order_link}" if order_link else " Shall I book it for you?"
        return f"Hi {first}, did you get a chance to think about {topic}?{cta}"
    return f"Hi {first}, one last note from us about {topic}. Reply anytime if you'd like to go ahead."
