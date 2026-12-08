"""Setup: learn the business (name, description, tone, products and prices) from its website,
so replies sound like the brand. The owner reviews everything before saving."""
import html
import json
import re

import httpx
from sqlalchemy.orm import Session

from . import llm
from .audit import audit
from .models import BusinessProfile


# ---------- Setup: learn the brand ----------
def fetch_site_text(url: str, client: httpx.Client | None = None) -> dict:
    c = client or httpx.Client(timeout=15.0, follow_redirects=True,
                               headers={"User-Agent": "Mozilla/5.0 (compatible; BrandReader/1.0)"})
    r = c.get(url)
    r.raise_for_status()
    page = r.text
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    desc = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', page, re.I)
    body = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
    body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    body = " ".join(body.split())
    return {"title": html.unescape(title.group(1).strip()) if title else "",
            "description": html.unescape(desc.group(1).strip()) if desc else "",
            "text": body[:6000]}


def learn_brand(db: Session, profile: BusinessProfile, url: str, client: httpx.Client | None = None) -> dict:
    site = fetch_site_text(url, client)
    profile.website = url
    result = {"source": "template"}
    out = llm.generate(
        "You read a business website and return JSON only with keys: name, description (2 sentences), "
        "tone (5 words max), audience (1 sentence), products (list of {name, price or null}). "
        "Use only facts on the page. Do not invent prices.",
        f"TITLE: {site['title']}\nMETA: {site['description']}\nPAGE: {site['text'][:4000]}",
        db=db, max_tokens=500, temperature=0.2)
    data = _parse_json(out)
    if isinstance(data, dict):
        result = {"source": "llm", **data}
        profile.name = profile.name or str(data.get("name") or "")[:200]
        profile.description = str(data.get("description") or profile.description)
        profile.tone = profile.tone or str(data.get("tone") or "")
        profile.audience = str(data.get("audience") or profile.audience)
        prods = data.get("products")
        if isinstance(prods, list) and prods and not profile.products_json:
            profile.products_json = [p for p in prods if isinstance(p, dict) and p.get("name")][:20]
    else:
        profile.name = profile.name or site["title"].split("|")[0].split("-")[0].strip()[:200]
        profile.description = profile.description or site["description"]
    profile.brand_notes = (site["description"] + "\n\n" + site["text"][:2500]).strip()
    audit(db, "reply-agent", "learn_brand", "business_profile", profile.id, url=url)
    db.flush()
    return result


def _parse_json(text: str | None):
    if not text:
        return None
    m = re.search(r"(\[.*\]|\{.*\})", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
