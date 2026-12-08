from app.models import AuditLog, Draft, Lead


def test_simulated_whatsapp_to_sent(auth, db, monkeypatch):
    monkeypatch.setattr("app.inbound.is_open", lambda hours, dt: True)  # shop open
    c = auth
    r = c.post("/api/simulate", json={"platform": "whatsapp", "sender_id": "15551234567", "name": "Priya",
                                      "text": "What are your opening hours?"})
    assert r.status_code == 200, r.text
    data = r.json()
    [d] = data["drafts"]
    assert d["type"] == "customer_reply" and d["status"] == "Pending"
    page = c.get("/review").text
    assert "What are your opening hours?" in page
    r = c.post(f"/drafts/{d['id']}/approve-send", data={"csrf": c.csrf, "text": d["text"]}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    draft = db.get(Draft, d["id"])
    assert draft.status == "Sent" and draft.lead.stage == "Contacted"
    assert db.query(AuditLog).filter_by(action="send", entity_id=draft.id).count() == 1


def test_csrf_required(auth):
    r = auth.post("/chat", data={"text": "hi", "csrf": "wrong"})
    assert r.status_code == 400


def test_pages_render(auth):
    for path in ["/", "/inbox", "/inbox?badge=hot", "/review", "/chat", "/profile", "/settings",
                 "/simulator", "/reports", "/health"]:
        assert auth.get(path).status_code == 200, path


def test_tokens_saved_encrypted_and_blank_by_default(auth, db):
    page = auth.get("/settings").text
    assert 'name="WHATSAPP_ACCESS_TOKEN" type="password" value=""' in page
    auth.post("/settings", data={"csrf": auth.csrf, "WHATSAPP_ACCESS_TOKEN": "EAAG-secret-123456"})
    from app.models import Setting
    from app.security import get_token
    db.expire_all()
    row = db.get(Setting, "token:WHATSAPP_ACCESS_TOKEN")
    assert row.value and "EAAG" not in row.value
    assert get_token(db, "WHATSAPP_ACCESS_TOKEN") == "EAAG-secret-123456"


def test_lead_stage_rules_via_ui(auth, db):
    r = auth.post("/api/simulate", json={"platform": "messenger", "sender_id": "PSID42", "name": "Alex",
                                         "text": "I want a refund, my order arrived broken"})
    lead_id = r.json()["lead_id"]
    assert db.get(Lead, lead_id).needs_human
    auth.post(f"/leads/{lead_id}/update", data={"csrf": auth.csrf, "stage": "Won", "follow_up_date": "2026-12-20"})
    db.expire_all()
    l = db.get(Lead, lead_id)
    assert l.stage == "Won" and l.follow_up_date is None


def test_login_required(client):
    r = client.get("/inbox", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] in ("/login",)


def test_outside_hours_message_once_per_day(auth, db, monkeypatch):
    monkeypatch.setattr("app.inbound.is_open", lambda hours, dt: False)  # shop closed
    for i in range(2):
        r = auth.post("/api/simulate", json={"platform": "whatsapp", "sender_id": "1", "name": "N",
                                             "text": "What are your opening hours?", "message_id": f"m{i}"})
    lead = db.get(Lead, r.json()["lead_id"])
    outside = [d for d in lead.drafts if d.brief == "outside-hours"]
    assert len(outside) == 1 and "closed" in outside[0].text
