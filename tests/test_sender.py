from datetime import timedelta

import httpx
import pytest

from app import sender
from app.models import AuditLog, Draft, Lead, utcnow
from app.sender import SendBlocked, build_request, send_draft


def mk(db, last_hours=1, channel="whatsapp", platform="whatsapp", type_="customer_reply"):
    l = Lead(business_id=1, platform=platform, sender_external_id="155", name="Priya",
             last_customer_message_at=utcnow() - timedelta(hours=last_hours))
    d = Draft(lead=l, type=type_, channel=channel, text="Hello!", status="Pending")
    db.add_all([l, d])
    db.flush()
    return d


def test_whatsapp_payload_in_window(db, sample):
    url, _, payload = build_request(db, mk(db, 23.9))
    assert url.endswith("/messages") and payload["type"] == "text" and payload["text"]["body"] == "Hello!"


def test_whatsapp_blocked_after_24h_unless_template(db, sample):
    d = mk(db, 24.1)
    with pytest.raises(SendBlocked):
        build_request(db, d)
    _, _, payload = build_request(db, d, template="follow_up_v1")
    assert payload["type"] == "template" and payload["template"]["name"] == "follow_up_v1"


def test_handoff_never_sent(db, sample):
    with pytest.raises(SendBlocked):
        send_draft(db, mk(db, type_="handoff"), "me")


def test_mock_send_marks_sent_and_contacted(db, sample):
    d = send_draft(db, mk(db), "owner@example.com")
    assert d.status == "Sent" and d.lead.stage == "Contacted" and d.sent_message_id.startswith("mock-")
    assert db.query(AuditLog).filter_by(action="send").count() == 1


def test_real_send_retries_then_succeeds(db, sample, monkeypatch):
    monkeypatch.setattr(sender.settings, "MOCK_SEND", False)
    monkeypatch.setattr(sender, "get_token", lambda db, k: "tok" if "TOKEN" in k else "123")
    monkeypatch.setattr(sender.time, "sleep", lambda s: None)
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(503) if len(calls) < 3 else httpx.Response(200, json={"messages": [{"id": "wamid.X"}]})
    d = send_draft(db, mk(db), "me", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert d.status == "Sent" and d.sent_message_id == "wamid.X" and len(calls) == 3
    assert calls[0].headers["Authorization"] == "Bearer tok"


def test_real_send_failure_sets_failed(db, sample, monkeypatch):
    monkeypatch.setattr(sender.settings, "MOCK_SEND", False)
    monkeypatch.setattr(sender, "get_token", lambda db, k: "tok")
    d = send_draft(db, mk(db, channel="messenger", platform="messenger"), "me",
                   client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(400, text="bad"))))
    assert d.status == "Failed" and "400" in d.error
