"""Onboarding: learn the business from its website (workflow: connect channels -> paste website
-> agent reads it -> owner reviews what it learned -> go live).

crawl() reads the home page plus up to a few same-site pages that look useful (FAQ, about,
menu, shop, products, pricing, delivery, shipping, returns, contact). learn() extracts:
  * products and prices from schema.org JSON-LD, then from "name ... ₹900" style lines
  * FAQs from FAQPage JSON-LD, then from headings / <summary> / <dt> ending in "?"
  * name, description, tone and audience (LLM when on; title and meta description otherwise)
Every price must appear on the site: anything the LLM returns that is not on the page is
dropped. Nothing is saved to the profile until the owner ticks it on the Onboarding page.
"""
import html
import json
import re
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy.orm import Session

from . import llm
from .audit import audit
from .models import FAQ, BusinessProfile, utcnow
from .profile import refresh_embedding
from .sales import clean_products

USEFUL = re.compile(r"(faq|question|help|about|menu|shop|store|product|collection|catalog|price|pricing|"
                    r"deliver|shipping|return|refund|policy|contact|order|service)", re.I)
CURRENCY = {"₹": "INR", "rs": "INR", "rs.": "INR", "inr": "INR", "$": "USD", "usd": "USD", "€": "EUR",
            "eur": "EUR", "£": "GBP", "gbp": "GBP"}
PRICE_RE = re.compile(r"(₹|rs\.?|inr|\$|usd|€|eur|£|gbp)\s?(\d{1,3}(?:,\d{2,3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)", re.I)
TAG_WORDS = {"hours": ["hour", "open", "timing", "close"], "delivery": ["deliver", "shipping", "ship"],
             "price": ["price", "cost", "how much", "charge"], "refund": ["refund", "return", "money back", "cancel"],
             "payment": ["pay", "upi", "card", "cash"], "order": ["order", "book"],
             "allergy": ["allerg", "nut", "gluten", "vegan", "egg"], "location": ["where", "address", "location"]}


def _client(client: httpx.Client | None) -> httpx.Client:
    return client or httpx.Client(timeout=15.0, follow_redirects=True,
                                  headers={"User-Agent": "Mozilla/5.0 (compatible; KabirOnboarding/1.0)"})


def crawl(url: str, client: httpx.Client | None = None, max_pages: int = 6) -> list[dict]:
    c = _client(client)
    r = c.get(url)
    r.raise_for_status()
    pages = [{"url": str(r.url), "html": r.text}]
    host = urlparse(str(r.url)).netloc
    seen = {str(r.url).rstrip("/")}
    links = []
    for href, label in re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', r.text, re.S | re.I):
        full = urljoin(str(r.url), href.strip())
        p = urlparse(full)
        if p.scheme not in ("http", "https") or p.netloc != host:
            continue
        if re.search(r"\.(jpg|jpeg|png|gif|webp|svg|pdf|zip|mp4)$", p.path, re.I):
            continue
        key = full.split("?")[0].rstrip("/")
        if key in seen or not USEFUL.search(p.path + " " + re.sub(r"<[^>]+>", "", label)):
            continue
        seen.add(key)
        links.append(full)
    for link in links[: max_pages - 1]:
        try:
            rr = c.get(link)
            if rr.status_code < 400 and "html" in rr.headers.get("content-type", "text/html"):
                pages.append({"url": str(rr.url), "html": rr.text})
        except httpx.HTTPError:
            continue
    return pages


def page_text(page_html: str) -> str:
    body = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", page_html, flags=re.S | re.I)
    body = re.sub(r"<(br|/p|/div|/li|/h\d|/tr|/dt|/dd|/summary)[^>]*>", "\n", body, flags=re.I)
    body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    lines = [" ".join(line.split()) for line in body.split("\n")]
    return "\n".join(line for line in lines if line)


def _jsonld(page_html: str) -> list:
    out = []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page_html, re.S | re.I):
        try:
            data = json.loads(html.unescape(block.strip()))
        except json.JSONDecodeError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop(0)
            if isinstance(item, dict):
                out.append(item)
                for k in ("@graph", "mainEntity", "itemListElement", "item", "hasOfferCatalog"):
                    v = item.get(k)
                    if isinstance(v, dict):
                        stack.append(v)
                    elif isinstance(v, list):
                        stack.extend(v)
    return out


def _types(item: dict) -> set:
    t = item.get("@type", [])
    return {str(x).lower() for x in (t if isinstance(t, list) else [t])}


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def extract_products(pages: list[dict]) -> list[dict]:
    found: dict[str, dict] = {}
    for pg in pages:
        for item in _jsonld(pg["html"]):
            if "product" in _types(item) and item.get("name"):
                offers = item.get("offers") or {}
                offers = offers[0] if isinstance(offers, list) and offers else offers
                price = _num(offers.get("price") or offers.get("lowPrice")) if isinstance(offers, dict) else None
                cur = (offers.get("priceCurrency") if isinstance(offers, dict) else None) or "INR"
                found.setdefault(str(item["name"]).strip().lower(),
                                 {"name": str(item["name"]).strip()[:120], "price": price, "currency": cur,
                                  "source": pg["url"]})
        for line in page_text(pg["html"]).split("\n"):
            m = PRICE_RE.search(line)
            if not m or len(line) > 120:
                continue
            name = line[: m.start()].strip(" -–—:|·•*")
            name = re.sub(r"\s*(price|starting at|from|only|just)\s*$", "", name, flags=re.I).strip(" -–—:|")
            if not (2 < len(name) <= 80) or not re.search(r"[A-Za-z]", name) or name.endswith("?"):
                continue
            cur = CURRENCY.get(m.group(1).lower(), "INR")
            found.setdefault(name.lower(), {"name": name, "price": _num(m.group(2)), "currency": cur,
                                            "source": pg["url"]})
    return list(found.values())[:30]


def extract_faqs(pages: list[dict]) -> list[dict]:
    found: dict[str, dict] = {}
    for pg in pages:
        for item in _jsonld(pg["html"]):
            if "question" in _types(item) and item.get("name"):
                ans = item.get("acceptedAnswer") or {}
                text = ans.get("text") if isinstance(ans, dict) else ""
                if text:
                    q = html.unescape(str(item["name"])).strip()
                    found.setdefault(q.lower(), {"question": q, "answer": page_text(str(text))[:600],
                                                 "source": pg["url"]})
        # <h2-5>/<summary>/<dt>/<strong> ending with "?" followed by the next block of text
        for m in re.finditer(r"<(h[2-5]|summary|dt|strong|b)[^>]*>(.*?)</\1>(.*?)(?=<(?:h[2-5]|summary|dt)[^>]*>|$)",
                             pg["html"], re.S | re.I):
            q = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).split())
            if not q.endswith("?") or len(q) > 200:
                continue
            a = " ".join(page_text(m.group(3)).split())[:600]
            if len(a) >= 10:
                found.setdefault(q.lower(), {"question": q, "answer": a, "source": pg["url"]})
    return list(found.values())[:30]


def guess_tags(question: str, answer: str = "") -> str:
    t = f"{question} {answer}".lower()
    return ",".join(tag for tag, words in TAG_WORDS.items() if any(w in t for w in words))


def learn(db: Session, profile: BusinessProfile, url: str, client: httpx.Client | None = None) -> dict:
    """Read the site and store a proposal in profile.onboarding_json for the owner to review."""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    pages = crawl(url, client)
    home = pages[0]["html"]
    title = re.search(r"<title[^>]*>(.*?)</title>", home, re.S | re.I)
    desc = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', home, re.I)
    title = html.unescape(title.group(1).strip()) if title else ""
    all_text = "\n\n".join(f"[{p['url']}]\n{page_text(p['html'])}" for p in pages)
    proposal = {
        "url": url, "pages": [p["url"] for p in pages], "learned_at": utcnow().isoformat(timespec="seconds"),
        "source": "rules",
        "name": re.split(r"\s[|\-–—]\s", title)[0].strip()[:200] if title else "",
        "description": html.unescape(desc.group(1).strip()) if desc else "",
        "tone": "", "audience": "",
        "products": extract_products(pages), "faqs": extract_faqs(pages),
    }
    if llm.available():
        out = llm.generate(
            "You read a small business's website and return JSON only with keys: name, description "
            "(2 sentences), tone (brand voice in 5 words max), audience (1 sentence), faqs (list of "
            "{question, answer}, max 12, only questions the site answers), products (list of "
            "{name, price or null, currency}). Use only facts on the pages. Never invent prices.",
            all_text[:9000], db=db, max_tokens=1200, temperature=0.1, json_mode=True)
        data = _parse(out)
        if isinstance(data, dict):
            proposal["source"] = "llm+rules"
            for k in ("name", "description", "tone", "audience"):
                if data.get(k) and (k != "name" or not proposal["name"]):
                    proposal[k] = str(data[k])[:500]
            site_numbers = {n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", all_text)}
            have = {p["name"].lower() for p in proposal["products"]}
            for p in data.get("products") or []:
                if not isinstance(p, dict) or not p.get("name") or str(p["name"]).lower() in have:
                    continue
                price = _num(p.get("price"))
                if price is not None and f"{price:g}" not in site_numbers and str(int(price)) not in site_numbers:
                    continue  # price not on the website: drop it
                proposal["products"].append({"name": str(p["name"])[:120], "price": price,
                                             "currency": str(p.get("currency") or "INR")[:3], "source": "AI"})
            haveq = {f["question"].lower() for f in proposal["faqs"]}
            for f in data.get("faqs") or []:
                if isinstance(f, dict) and f.get("question") and f.get("answer") and str(f["question"]).lower() not in haveq:
                    nums = re.findall(r"\d[\d,]*", str(f["answer"]))
                    if all(n.replace(",", "") in site_numbers for n in nums):
                        proposal["faqs"].append({"question": str(f["question"])[:300],
                                                 "answer": str(f["answer"])[:600], "source": "AI"})
    for f in proposal["faqs"]:
        f["tags"] = guess_tags(f["question"], f["answer"])
    profile.onboarding_json = proposal
    profile.website = url
    profile.brand_notes = (proposal["description"] + "\n\n" + all_text[:2500]).strip()
    audit(db, "reply-agent", "learn_website", "business_profile", profile.id, url=url,
          faqs=len(proposal["faqs"]), products=len(proposal["products"]))
    db.flush()
    return proposal


def apply(db: Session, profile: BusinessProfile, form: dict) -> dict:
    """Save what the owner ticked. `form` holds name/description/tone/audience, faq_<i>, product_<i>."""
    prop = profile.onboarding_json or {}
    changed = {"faqs": 0, "products": 0, "fields": []}
    for k in ("name", "description", "tone", "audience"):
        if form.get(f"use_{k}") and str(form.get(k) or "").strip():
            setattr(profile, k, str(form[k]).strip()[:500 if k != "name" else 200])
            changed["fields"].append(k)
    existing_q = {f.question.strip().lower() for f in profile.faqs}
    for i, f in enumerate(prop.get("faqs", [])):
        if form.get(f"faq_{i}") and f["question"].strip().lower() not in existing_q:
            faq = FAQ(question=f["question"], answer=str(form.get(f"faq_answer_{i}") or f["answer"]).strip(),
                      tags=f.get("tags", ""))
            refresh_embedding(faq)
            profile.faqs.append(faq)
            changed["faqs"] += 1
    products = clean_products(profile.products_json)
    names = {str(p.get("name", "")).lower() for p in products}
    for i, p in enumerate(prop.get("products", [])):
        if form.get(f"product_{i}") and p["name"].lower() not in names:
            products.append({"name": p["name"], "price": p.get("price"), "currency": p.get("currency") or "INR"})
            changed["products"] += 1
    profile.products_json = products
    prop = dict(prop, applied_at=utcnow().isoformat(timespec="seconds"))
    profile.onboarding_json = prop
    audit(db, "owner", "apply_onboarding", "business_profile", profile.id, **{k: v for k, v in changed.items() if k != "fields"})
    db.flush()
    return changed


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
