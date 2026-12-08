import math
import re

from .config import settings
from .llm import embed

STOP = set("""a an the and or but if is are was were be been am i you we they he she it my your our
their me us them this that these those to of in on at for with from by about as do does did have has
had can could would should will shall may might please hi hello hey thanks thank what when where which
who how why there here any some so just get got want need know tell let""".split())


def tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9ऀ-ॿ]+", text.lower())
    out = set()
    for w in words:
        if w in STOP or len(w) < 2:
            continue
        out.add(w[:-1] if w.endswith("s") and len(w) > 3 else w)
    return out


def keyword_score(msg_tokens: set[str], faq) -> float:
    faq_tokens = tokens(faq.question) | tokens(faq.tags.replace(",", " "))
    if not msg_tokens or not faq_tokens:
        return 0.0
    overlap = len(msg_tokens & faq_tokens)
    msg_side = overlap / max(1, min(len(msg_tokens), 3))
    # Also credit messages that fully cover a short FAQ question, so extra words such as a
    # place name ("Do you deliver to Koramangala?") don't push a clear match under the bar.
    q_tokens = tokens(faq.question)
    faq_side = len(msg_tokens & q_tokens) / len(q_tokens) if q_tokens else 0.0
    return min(1.0, max(msg_side, faq_side))


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def match_faqs(text: str, faqs: list, threshold: float | None = None, top: int = 3) -> list[tuple]:
    """Return [(faq, score)] best first. 0.5 keyword + 0.5 embedding; keywords only if embeddings fail."""
    threshold = settings.FAQ_MATCH_THRESHOLD if threshold is None else threshold
    msg_tokens = tokens(text)
    msg_vec = embed(text)
    scored = []
    for f in faqs:
        if not f.active:
            continue
        ks = keyword_score(msg_tokens, f)
        if msg_vec and f.embedding:
            score = 0.5 * ks + 0.5 * cosine(msg_vec, f.embedding)
        else:
            score = ks
        if score >= threshold:
            scored.append((f, round(score, 3)))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:top]
