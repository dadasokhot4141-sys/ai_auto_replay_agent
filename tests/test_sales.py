from datetime import timedelta

import httpx

from app import team_chat
from app.brand import learn_brand
from app.followups import run_follow_ups
from app.models import ChatMessage, Draft, Lead, Message, utcnow
from app.pipeline import make_draft
from app.sales import closing_line, detect_intent, match_products


def lead(db, name="Sana Iyer", platform="whatsapp", stage="New"):
    l = Lead(business_id=1, platform=platform, sender_external_id="x" + name, name=name, stage=stage)
    db.add(l)
    db.flush()
    return l


def test_detect_intent():
    assert detect_intent("I want to order a chocolate cake") == "buy"
    assert detect_intent("how do I pay?") == "buy"
    assert detect_intent("Can I book one for Sunday") == "buy"
    assert detect_intent("how much is the red velvet?") == "interest"
    assert detect_intent("what are your hours") == "none"


def test_match_products(sample):
    names = [p["name"] for p in match_products("price of red velvet cake?", sample.products_json)]
    assert names[0] == "Red velvet cake 1kg"
    assert match_products("opening hours", sample.products_json) == []


def test_price_from_product_list_without_faq(db, sample):
    l = lead(db)
    [d] = make_draft(db, l, "customer_reply", "How much is the red velvet cake?", "whatsapp")
    assert d.type == "customer_reply" and "₹1100" in d.text
    assert "https://sunrisebakery.example/order" in d.text  # nudge toward the order
    assert any(s["question"].startswith("Product:") for s in d.sources_json)
    assert l.stage == "Interested" and l.interest == "Red velvet cake 1kg" and not l.buying_signal


def test_ready_to_buy_is_hot_lead_with_alert(db, sample):
    l = lead(db, name="Ravi")
    [d] = make_draft(db, l, "customer_reply", "I want to order a chocolate cake for Friday", "whatsapp")
    assert l.buying_signal and l.stage == "Interested"
    assert "place your order here: https://sunrisebakery.example/order" in d.text
    assert db.query(ChatMessage).filter(ChatMessage.text.like("%Hot lead%")).count() == 1
    make_draft(db, l, "customer_reply", "I want to order one more", "whatsapp")
    assert db.query(ChatMessage).filter(ChatMessage.text.like("%Hot lead%")).count() == 1  # alert once


def test_no_order_link_asks_for_details(sample):
    assert "quantity" in closing_line("", "buy")
    assert closing_line("", "none") == ""


def test_public_comment_has_no_sales_link(db, sample):
    [d] = make_draft(db, lead(db, platform="instagram"), "customer_reply", "price of red velvet cake?",
                     "instagram_comment")
    assert "http" not in d.text and len(d.text) <= 200


def _quiet_lead(db, days, count=0):
    l = lead(db, name=f"Q{days}{count}", stage="Interested")
    l.interest, l.follow_up_count = "Chocolate cake 1kg", count
    old = utcnow() - timedelta(days=days)
    db.add_all([Message(lead=l, direction="in", platform="whatsapp", text="How much?", created_at=old),
                Message(lead=l, direction="out", platform="whatsapp", text="₹900", created_at=old)])
    db.commit()
    return l


def test_follow_up_cadence(db, sample):
    _quiet_lead(db, days=0.5)            # too soon for follow-up 1 (day 1)
    _quiet_lead(db, days=2, count=1)     # too soon for follow-up 2 (day 3)
    due = _quiet_lead(db, days=1.5)      # due for follow-up 1
    assert run_follow_ups(db) == 1
    d = db.query(Draft).filter_by(type="follow_up").one()
    assert d.lead_id == due.id and "chocolate cake" in d.text
    assert run_follow_ups(db) == 0       # a pending one already exists


def test_follow_up_stops_when_customer_replied(db, sample):
    l = _quiet_lead(db, days=5)
    db.add(Message(lead=l, direction="in", platform="whatsapp", text="ok thinking"))
    db.commit()
    assert run_follow_ups(db) == 0


def test_second_follow_up_mentions_order_link(db, sample):
    l = _quiet_lead(db, days=4, count=1)
    [d] = make_draft(db, l, "follow_up", "", "whatsapp")
    assert "order here" in d.text and "sunrisebakery.example" in d.text


def test_customer_reply_resets_cadence(auth, db):
    r = auth.post("/api/simulate", json={"platform": "whatsapp", "sender_id": "77", "name": "Neha",
                                         "text": "How much is the chocolate cake?"})
    l = db.get(Lead, r.json()["lead_id"])
    l.follow_up_count = 2
    db.commit()
    auth.post("/api/simulate", json={"platform": "whatsapp", "sender_id": "77", "text": "ok, and delivery?"})
    db.expire_all()
    assert db.get(Lead, l.id).follow_up_count == 0


def test_send_all_safe(auth, db, monkeypatch):
    monkeypatch.setattr("app.inbound.is_open", lambda hours, dt: True)
    auth.post("/api/simulate", json={"platform": "whatsapp", "sender_id": "1", "text": "What are your opening hours?"})
    auth.post("/api/simulate", json={"platform": "messenger", "sender_id": "2", "text": "I want a refund, it was broken"})
    r = auth.post("/review/send-safe", data={"csrf": auth.csrf}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    sent = db.query(Draft).filter_by(status="Sent").all()
    assert len(sent) == 2  # FAQ reply + holding reply for the refund customer
    assert db.query(Draft).filter_by(type="handoff", status="Pending").count() == 1


def test_won_with_order_value(auth, db):
    r = auth.post("/api/simulate", json={"platform": "whatsapp", "sender_id": "5", "name": "Om",
                                         "text": "I want to order a chocolate cake"})
    lid = r.json()["lead_id"]
    auth.post(f"/leads/{lid}/update", data={"csrf": auth.csrf, "stage": "Won", "order_value": "900",
                                            "interest": "Chocolate cake 1kg"})
    db.expire_all()
    l = db.get(Lead, lid)
    assert l.stage == "Won" and l.order_value == 900 and not l.buying_signal
    assert "900" in auth.get("/reports").text


def test_team_chat(db, sample):
    l = lead(db, name="Hot Harry")
    make_draft(db, l, "customer_reply", "I want to order a chocolate cake", "whatsapp")
    db.commit()
    assert "Hot Harry" in team_chat.handle(db, "any hot leads?").text
    assert "Last 24 hours" in team_chat.handle(db, "today's sales?").text
    assert "follow-up" in team_chat.handle(db, "run follow-ups").text
    assert "Try" in team_chat.handle(db, "hello").text


def test_learn_brand_without_llm(db):
    from app.profile import get_profile
    page = ('<html><head><title>Rose Tailors | Home</title><meta name="description" '
            'content="Custom tailoring in Pune."></head><body><script>x</script>Suits and kurtas.</body></html>')
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
    p = get_profile(db)
    learn_brand(db, p, "https://rose.example", client=c)
    assert p.name == "Rose Tailors" and p.description == "Custom tailoring in Pune." and "kurtas" in p.brand_notes


def test_bad_product_list_is_ignored_not_fatal():
    """FAQ JSON pasted into the Products box used to crash every reply job."""
    from app.sales import clean_products, products_error
    pasted = {"faqs": [{"question": "Who is it for?", "answer": "Students."}]}
    assert clean_products(pasted) == []
    assert match_products("What are your opening hours?", pasted) == []
    assert match_products("cake", ["cake", None, {"name": "Chocolate cake 1kg"}]) == [{"name": "Chocolate cake 1kg"}]
    assert products_error(pasted) and products_error([{"price": 5}])
    assert products_error([]) is None and products_error([{"name": "Cake", "price": 900}]) is None
