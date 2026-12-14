"""End-to-end tests for the message-flow diagram: gateway -> queue -> CRM -> intent check ->
search -> reply -> approval policy -> 24h rule -> send -> stage/analytics -> follow-ups,
plus website onboarding and the sales score."""
import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import patch

import httpx
import respx
from sqlalchemy import select

from app import brain, jobqueue, llm, onboarding
from app.inbound import InboundEvent, normalize
from app.models import ChatMessage, Draft, Job, Lead, Message, utcnow
from app.pipeline import make_draft
from app.profile import get_profile

WA = {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": {
    "contacts": [{"wa_id": "15550001", "profile": {"name": "Priya"}}],
    "messages": [{"from": "15550001", "id": "wamid.Q1", "type": "text",
                  "text": {"body": "What are your opening hours?"}}]}}]}]}


def sign(body: bytes):
    return "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()


def ev(text, sender="s1", mid=None, platform="whatsapp", name="Asha"):
    return InboundEvent(platform=platform, kind="dm", sender_id=sender, sender_name=name, text=text,
                        platform_message_id=mid or f"m-{abs(hash((text, sender)))}")


def lead(db, name="Kiran", platform="whatsapp"):
    l = Lead(business_id=1, platform=platform, sender_external_id="x" + name, name=name,
             last_customer_message_at=utcnow())
    db.add(l)
    db.flush()
    return l


# ---------- 1-2: gateway + queue ----------
def test_webhook_enqueues_then_worker_processes(client, sample, db):
    body = json.dumps(WA).encode()
    h = {"X-Hub-Signature-256": sign(body), "Content-Type": "application/json"}
    r = client.post("/webhook", content=body, headers=h)
    assert r.json() == {"ok": True, "events": 1, "queued": 1, "duplicates": 0}
    r = client.post("/webhook", content=body, headers=h)  # Meta resends: deduped at the gateway
    assert r.json()["queued"] == 0 and r.json()["duplicates"] == 1
    assert db.query(Message).count() == 0  # nothing processed yet: the queue holds it
    [job] = jobqueue.drain(db)
    assert job.status == "done" and job.attempts == 1
    d = db.scalars(select(Draft)).first()
    assert [t["node"] for t in d.trace_json][:5] == ["A", "B", "C", "D", "E"]


def test_queue_retries_then_dead_letter_alerts(db, sample, monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("db hiccup")
    monkeypatch.setattr("app.inbound.process_inbound", boom)
    job = jobqueue.enqueue_event(db, ev("hi there", mid="boom-1"))
    jobqueue.drain(db, include_delayed=True)
    db.expire_all()
    job = db.get(Job, job.id)
    assert job.status == "dead" and job.attempts == 3 and len(calls) == 3 and "db hiccup" in job.last_error
    assert db.query(ChatMessage).filter(ChatMessage.text.like("%could not be processed%")).count() == 1
    monkeypatch.undo()
    assert jobqueue.retry(db, job.id)
    jobqueue.drain(db)
    assert db.get(Job, job.id).status == "done"


def test_worker_thread_drains(db, sample):
    jobqueue.enqueue_event(db, ev("What are your opening hours?", mid="thread-1"))
    w = jobqueue.Worker(poll=0.05).start()
    import time
    for _ in range(60):
        db.expire_all()
        if db.scalar(select(Job.status)) == "done":
            break
        time.sleep(0.05)
    w.stop()
    assert db.scalar(select(Job.status)) == "done"


# ---------- 4: intent check ----------
def test_rule_intents():
    cases = {"What are your opening hours?": "question", "How much is the red velvet?": "price",
             "I want to order a chocolate cake": "buy", "The cake was stale and the delivery was late": "complaint",
             "I want my money back": "refund", "Hi!": "chitchat", "thanks so much": "chitchat",
             "asdf qwer": "unknown"}
    for text, want in cases.items():
        assert brain.rule_intent(text) == want, text


def test_llm_intent_used_but_rules_win_for_complaints(db, monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    with patch("app.brain.llm.generate", return_value='{"intent": "price", "confidence": 0.92}'):
        r = brain.classify_intent("whats the damage for a red velvet", db)
    assert r == {"intent": "price", "confidence": 0.92, "source": "llm"}
    with patch("app.brain.llm.generate", return_value='{"intent": "question", "confidence": 0.99}') as g:
        r = brain.classify_intent("your cake was rotten, I want a refund", db)
    assert r["intent"] == "refund" and r["source"] == "rules" and not g.called
    with patch("app.brain.llm.generate", return_value="not json"):
        assert brain.classify_intent("Hi!", db)["source"] == "rules"


def test_chitchat_gets_greeting_and_unknown_goes_to_human(db, sample):
    l = lead(db)
    [d] = make_draft(db, l, "customer_reply", "Hi!", "whatsapp")
    assert d.intent == "chitchat" and "How can I help" in d.text and "Sunrise Bakery" in d.text
    drafts = make_draft(db, lead(db, "Om"), "customer_reply", "zxcv bnm", "whatsapp")
    assert drafts[0].type == "handoff" and drafts[0].intent == "unknown"
    assert [t["node"] for t in drafts[1].trace_json][-3:] == ["H", "K", "L"]


# ---------- 4e: sales score ----------
def test_sales_score_hot_warm_cold(auth, db):
    def sim(sender, text):
        return auth.post("/api/simulate", json={"platform": "whatsapp", "sender_id": sender, "text": text}).json()
    hot, price, warm, cold = (sim("h", "I want to order a chocolate cake"), sim("p", "How much is the red velvet cake?"),
                              sim("w", "what are your prices?"), sim("c", "Do you deliver to Koramangala?"))
    assert hot["temperature"] == "hot" and hot["score"] >= 80 and hot["intent"] == "buy"
    assert price["temperature"] == "hot" and price["intent"] == "price"  # diagram: Price/Buy -> HOT
    assert db.query(ChatMessage).filter(ChatMessage.text.like("%Hot lead%")).count() == 2  # one alert each
    assert warm["temperature"] == "warm" and warm["intent"] == "price"
    assert cold["temperature"] == "cold" and cold["intent"] == "question"
    assert "Score" in auth.get("/inbox").text and "hot" in auth.get(f"/leads/{hot['lead_id']}").text


# ---------- 5: approval policy ----------
def _sim(auth, sender, text):
    return auth.post("/api/simulate", json={"platform": "whatsapp", "sender_id": sender, "text": text}).json()


def test_policy_auto_safe_sends_faq_answers_only(auth, db, monkeypatch):
    monkeypatch.setattr("app.inbound.is_open", lambda h, dt: True)
    get_profile(db).approval_mode = "auto_safe"
    db.commit()
    faq = _sim(auth, "a1", "What are your opening hours?")
    price = _sim(auth, "a2", "How much is the red velvet cake?")
    refund = _sim(auth, "a3", "I want a refund, it was broken")
    assert faq["drafts"][0]["status"] == "Sent"
    assert price["drafts"][0]["status"] == "Pending"
    statuses = {d["type"]: d["status"] for d in refund["drafts"]}
    assert statuses == {"handoff": "Pending", "customer_reply": "Sent"}  # holding reply goes out


def test_policy_full_auto_sends_prices_but_never_sensitive(auth, db, monkeypatch):
    monkeypatch.setattr("app.inbound.is_open", lambda h, dt: True)
    get_profile(db).approval_mode = "full_auto"
    db.commit()
    price = _sim(auth, "f1", "How much is the red velvet cake?")
    assert price["drafts"][0]["status"] == "Sent"
    assert price["drafts"][0]["trace"][-4:] == ["M", "N", "P", "Q"]
    allergy = _sim(auth, "f2", "Is the chocolate cake nut free? My son is allergic.")
    assert all(d["status"] == "Pending" for d in allergy["drafts"] if d["type"] == "handoff")


def test_review_all_is_default(auth, db):
    r = _sim(auth, "r1", "What are your opening hours?")
    assert all(d["status"] == "Pending" for d in r["drafts"])
    assert get_profile(db).approval_mode == "review_all"


# ---------- 5: WhatsApp 24-hour rule ----------
def test_whatsapp_template_used_after_24h(db, sample):
    from app.sender import send_draft
    p = get_profile(db)
    p.whatsapp_template, p.whatsapp_template_lang = "follow_up_reminder", "en"
    l = lead(db)
    l.last_customer_message_at = utcnow() - timedelta(hours=30)
    d = Draft(lead=l, type="follow_up", channel="whatsapp", text="Hi!", status="Pending", trace_json=[])
    db.add(d)
    db.flush()
    send_draft(db, d, "me")
    assert d.status == "Sent"
    out = db.scalars(select(Message).where(Message.direction == "out")).one()
    assert out.raw_json["request"]["type"] == "template"
    assert [t["node"] for t in d.trace_json][:2] == ["M", "O"]


# ---------- follow-ups through the reply writer ----------
def test_follow_up_llm_rewrite_is_fact_checked(db, sample):
    l = lead(db)
    l.interest = "Chocolate cake 1kg"
    with patch("app.pipeline.llm.generate", return_value="Hey Kiran! Still thinking about the chocolate cake? 🍫"):
        [d] = make_draft(db, l, "follow_up", "", "whatsapp")
    assert d.generated_by == "llm" and [t["node"] for t in d.trace_json][:2] == ["Q", "J"]
    with patch("app.pipeline.llm.generate", return_value="Chocolate cake now only ₹499!"):
        [d2] = make_draft(db, lead(db, "Ria"), "follow_up", "", "whatsapp")
    assert d2.generated_by == "rule"


# ---------- onboarding ----------
SITE = {
    "/": """<html><head><title>Rose Tailors | Pune</title><meta name="description" content="Custom tailoring in Pune.">
      <script type="application/ld+json">{"@type": "Product", "name": "Linen shirt", "offers": {"price": "1499", "priceCurrency": "INR"}}</script>
      </head><body><a href="/faq">FAQ</a> <a href="/menu">Price list</a> <a href="https://other.example/x">x</a>
      <a href="/blog/post">Blog</a></body></html>""",
    "/faq": """<html><body><h3>Do you do alterations?</h3><p>Yes, alterations take 2 days.</p>
      <h3>Where are you?</h3><p>FC Road, Pune, next to the bakery.</p>
      <script type="application/ld+json">{"@type": "FAQPage", "mainEntity": [{"@type": "Question",
       "name": "Do you deliver?", "acceptedAnswer": {"@type": "Answer", "text": "We deliver across Pune for ₹50."}}]}</script></body></html>""",
    "/menu": "<html><body><ul><li>Kurta stitching - ₹800</li><li>Suit stitching: Rs. 3,500</li></ul></body></html>",
}


def site_client():
    def handler(req):
        page = SITE.get(req.url.path)
        return httpx.Response(200, text=page, headers={"content-type": "text/html"}) if page else httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_onboarding_learns_products_and_faqs_then_owner_applies(db):
    p = get_profile(db)
    prop = onboarding.learn(db, p, "https://rose.example/", client=site_client())
    assert len(prop["pages"]) == 3 and prop["name"] == "Rose Tailors"
    prices = {x["name"]: x["price"] for x in prop["products"]}
    assert prices == {"Linen shirt": 1499, "Kurta stitching": 800, "Suit stitching": 3500}
    qs = {f["question"] for f in prop["faqs"]}
    assert {"Do you deliver?", "Do you do alterations?", "Where are you?"} <= qs
    assert not p.faqs and not p.products_json  # nothing saved before review
    form = {"use_name": "on", "name": "Rose Tailors", "product_0": "on", "product_1": "on"}
    form.update({f"faq_{i}": "on" for i in range(len(prop["faqs"]))})
    ch = onboarding.apply(db, p, form)
    assert ch["products"] == 2 and ch["faqs"] == len(prop["faqs"]) and p.name == "Rose Tailors"
    deliver = next(f for f in p.faqs if f.question == "Do you deliver?")
    assert "delivery" in deliver.tags


def test_onboarding_drops_llm_prices_not_on_site(db, monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    fake = json.dumps({"tone": "warm, expert", "products": [{"name": "Wedding sherwani", "price": 25000},
                                                            {"name": "Blouse stitching", "price": 800}],
                       "faqs": [{"question": "Rush orders?", "answer": "Yes, in 24 hours for ₹999 extra."}]})
    with patch("app.onboarding.llm.generate", return_value=fake):
        prop = onboarding.learn(db, get_profile(db), "rose.example", client=site_client())
    names = {x["name"] for x in prop["products"]}
    assert "Wedding sherwani" not in names and "Blouse stitching" in names  # 800 is on the site
    assert "Rush orders?" not in {f["question"] for f in prop["faqs"]}  # ₹999 is not on the site
    assert prop["tone"] == "warm, expert" and prop["source"] == "llm+rules"


def test_onboarding_pages(auth, db, monkeypatch):
    monkeypatch.setattr("app.onboarding._client", lambda c: site_client())
    r = auth.post("/onboarding/learn", data={"csrf": auth.csrf, "url": "https://rose.example"}, follow_redirects=True)
    assert "Kurta stitching" in r.text and "Do you do alterations?" in r.text
    r = auth.post("/onboarding/go-live", data={"csrf": auth.csrf, "approval_mode": "auto_safe"}, follow_redirects=True)
    db.expire_all()
    assert get_profile(db).approval_mode == "auto_safe" and get_profile(db).auto_send_enabled


# ---------- AI provider auto-detect ----------
@respx.mock
def test_auto_provider_uses_ollama_only_when_model_is_pulled(monkeypatch):
    monkeypatch.setattr(llm.settings, "LLM_PROVIDER", "auto")
    route = respx.get("http://localhost:11434/api/tags")
    route.mock(return_value=httpx.Response(200, json={"models": [{"name": "llama3.1:8b"}]}))
    assert llm.ollama_status(force=True)["ok"] and llm.provider() == "ollama"
    route.mock(return_value=httpx.Response(200, json={"models": [{"name": "mistral:latest"}]}))
    st = llm.ollama_status(force=True)
    assert not st["ok"] and "ollama pull llama3.1:8b" in st["detail"] and llm.provider() == "none"
    route.mock(side_effect=httpx.ConnectError("refused"))
    assert not llm.ollama_status(force=True)["ok"]
    llm._probe["at"] = 0.0


# ---------- dashboard ----------
def test_new_pages_render(auth):
    _sim(auth, "p1", "I want to order a chocolate cake")
    for path in ["/queue", "/onboarding", "/reports", "/inbox?badge=t-hot", "/review"]:
        r = auth.get(path)
        assert r.status_code == 200, path
    assert "Workflow path" in auth.get("/review").text
    assert "What customers asked" in auth.get("/reports").text


def test_old_database_gets_new_columns(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from app import db as dbmod
    url = f"sqlite:///{tmp_path}/old.db"
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(text('CREATE TABLE lead (id INTEGER PRIMARY KEY, business_id INTEGER, platform VARCHAR(20), '
                       'sender_external_id VARCHAR(100))'))
    old = dbmod.engine
    try:
        dbmod.configure(url)
        dbmod.migrate()  # what production start-up runs (init_db outside tests)
        cols = {c["name"] for c in inspect(dbmod.engine).get_columns("lead")}
        assert {"score", "temperature", "last_intent", "buying_signal"} <= cols
        with dbmod.engine.connect() as c:
            assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0002_indexes"
        assert inspect(dbmod.engine).has_table("job")
    finally:
        dbmod.engine = old
        dbmod.SessionLocal.configure(bind=old)
