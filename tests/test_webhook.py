import hashlib
import hmac
import json

from sqlalchemy import select

from app.inbound import normalize, process_inbound, verify_signature
from app.models import Lead, Message


def sign(body: bytes, secret="test-secret"):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


WA = {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": {
    "contacts": [{"wa_id": "15551234567", "profile": {"name": "Priya"}}],
    "messages": [{"from": "15551234567", "id": "wamid.1", "type": "text", "text": {"body": "What are your opening hours?"}}]}}]}]}


def test_signature():
    body = b'{"a":1}'
    assert verify_signature(body, sign(body), "test-secret")
    assert not verify_signature(body, sign(body, "nope"), "test-secret")
    assert not verify_signature(body, None, "test-secret")


def test_verify_get(client):
    r = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"})
    assert r.status_code == 200 and r.text == "42"
    assert client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "bad"}).status_code == 403


def test_post_signature_enforced(client, sample):
    body = json.dumps(WA).encode()
    assert client.post("/webhook", content=body, headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 403
    r = client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sign(body),
                                                        "Content-Type": "application/json"})
    assert r.status_code == 200 and r.json()["events"] == 1


def test_normalize_all_channels():
    ig = {"object": "instagram", "entry": [{"id": "IGME", "messaging": [
        {"sender": {"id": "u1"}, "message": {"mid": "m1", "text": "hi"}},
        {"sender": {"id": "IGME"}, "message": {"mid": "m2", "text": "echo", "is_echo": True}}],
        "changes": [{"field": "comments", "value": {"id": "c1", "text": "price?", "from": {"id": "u2", "username": "sam"},
                                                     "media": {"id": "p1"}}}]}]}
    fb = {"object": "page", "entry": [{"id": "PAGE", "messaging": [
        {"sender": {"id": "psid"}, "message": {"mid": "f1", "text": "hello"}, "referral": {"source": "ADS"}},
        {"sender": {"id": "psid"}, "delivery": {}}]}]}
    evs = normalize(ig) + normalize(fb) + normalize(WA)
    assert [(e.platform, e.kind) for e in evs] == [("instagram", "dm"), ("instagram", "comment"),
                                                    ("messenger", "dm"), ("whatsapp", "dm")]
    assert evs[1].post_id == "p1" and evs[2].source == "ad" and evs[3].sender_name == "Priya"


def test_duplicate_processed_once(db, sample):
    ev = normalize(WA)[0]
    assert process_inbound(db, ev) is not None
    assert process_inbound(db, normalize(WA)[0]) is None
    assert db.query(Message).count() == 1
    lead = db.scalar(select(Lead))
    assert lead.name == "Priya" and lead.stage == "New" and lead.last_customer_message_at
