from datetime import date, datetime, timedelta, timezone

from app.rules import apply_stage, detect_sensitive, is_follow_up_due, topics_covered, trim, within_whatsapp_window


def test_won_lost_clear_follow_up():
    d = date(2026, 1, 5)
    assert apply_stage("Won", d) is None
    assert apply_stage("Lost", d) is None
    assert apply_stage("Qualified", d) == d


def test_follow_up_due_on_and_after():
    d = date(2026, 1, 5)
    assert not is_follow_up_due("New", d, date(2026, 1, 4))
    assert is_follow_up_due("New", d, d)
    assert is_follow_up_due("Contacted", d, date(2026, 1, 9))
    assert not is_follow_up_due("Won", d, date(2026, 1, 9))


def test_whatsapp_window():
    now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
    assert within_whatsapp_window(now - timedelta(hours=23, minutes=59), now)
    assert not within_whatsapp_window(now - timedelta(hours=24, minutes=1), now)
    assert not within_whatsapp_window(None, now)


def test_sensitive_and_coverage():
    topics = [{"topic": "refund", "keywords": ["refund", "money back"]}]
    s = detect_sensitive("I want my MONEY BACK", topics)
    assert s == {"refund"}
    assert not topics_covered(s, [{"tags": "delivery"}])
    assert topics_covered(s, [{"tags": "refund, policy"}])


def test_trim_limit():
    assert len(trim("word " * 100, 200)) <= 200


def test_is_open():
    from app.rules import is_open
    hours = {"mon": ["08:00", "20:00"], "sun": None}
    assert is_open(hours, datetime(2026, 12, 7, 11, 30))       # Monday
    assert not is_open(hours, datetime(2026, 12, 7, 21, 0))
    assert not is_open(hours, datetime(2026, 12, 6, 11, 0))    # Sunday closed
