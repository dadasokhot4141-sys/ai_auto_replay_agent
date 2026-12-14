from unittest.mock import patch

import pytest

from app.models import Lead
from app.pipeline import ValidationFailed, make_draft
from app.profile import get_profile


def lead(db, name="Priya Shah", platform="whatsapp"):
    l = Lead(business_id=get_profile(db).id, platform=platform, sender_external_id="x" + name, name=name)
    db.add(l)
    db.flush()
    return l


def test_grounded_reply_with_sources(db, sample):
    [d] = make_draft(db, lead(db), "customer_reply", "What are your opening hours?", "whatsapp")
    assert d.type == "customer_reply" and d.status == "Pending" and d.generated_by == "template"
    assert "8am to 8pm" in d.text and d.text.startswith("Hi Priya!")
    assert d.sources_json[0]["question"] == "What are your opening hours?"
    assert d.auto_eligible


def test_sensitive_uncovered_goes_to_human(db, sample):
    l = lead(db)
    drafts = make_draft(db, l, "customer_reply", "I want a refund, my order arrived broken", "messenger")
    assert [d.type for d in drafts] == ["handoff", "customer_reply"]
    assert l.needs_human and "refund" in drafts[0].text
    assert not drafts[0].auto_eligible and drafts[1].auto_eligible
    assert all(d.status == "Pending" for d in drafts)


def test_sensitive_covered_gets_reply_not_auto(db, sample):
    from app.models import FAQ
    get_profile(db).faqs.append(FAQ(question="What is your refund policy?",
                                    answer="Refunds within 24 hours of pickup with a photo.", tags="refund"))
    db.flush()
    [d] = make_draft(db, lead(db), "customer_reply", "what is the refund policy", "whatsapp")
    assert d.type == "customer_reply" and "24 hours" in d.text and not d.auto_eligible


def test_no_match_handoff(db, sample):
    drafts = make_draft(db, lead(db), "customer_reply", "Do you sponsor football teams?", "whatsapp")
    assert drafts[0].type == "handoff"


def test_llm_good_output_used(db, sample):
    with patch("app.pipeline.llm.generate", return_value="We're open 8am to 8pm Mon-Thu! 😊"):
        get_profile(db).llm_enabled = True
        [d] = make_draft(db, lead(db), "customer_reply", "When do you open?  opening hours", "whatsapp")
    assert d.generated_by == "llm"


@pytest.mark.parametrize("bad", [None, "", "Our cake is ₹450 today!", "See https://evil.example", "x" * 900])
def test_llm_bad_output_falls_back(db, sample, bad):
    with patch("app.pipeline.llm.generate", return_value=bad):
        [d] = make_draft(db, lead(db, name=f"P{len(str(bad))}"), "customer_reply", "how much is a chocolate cake", "whatsapp")
    assert d.generated_by == "template" and "₹900" in d.text


def test_instagram_comment_short(db, sample):
    [d] = make_draft(db, lead(db, platform="instagram"), "customer_reply", "price of chocolate cake?", "instagram_comment")
    assert len(d.text) <= 200 and "DM" in d.text


def test_follow_up_and_sensitive_follow_up(db, sample):
    l = lead(db)
    [d] = make_draft(db, l, "follow_up", "", "whatsapp")
    assert d.type == "follow_up" and "checking in" in d.text
    drafts = make_draft(db, l, "follow_up", "customer said the cake made them sick", "whatsapp")
    assert drafts[0].type == "handoff"


def test_invalid_profile_blocks(db):
    with pytest.raises(ValidationFailed) as e:
        make_draft(db, lead(db), "customer_reply", "hi", "whatsapp")
    assert "faqs" in e.value.errors and "name" in e.value.errors


def test_extra_words_do_not_block_clear_faq_match(sample):
    from app.faq_match import match_faqs
    hits = match_faqs("Do you deliver to Koramangala?", sample.faqs)
    assert hits and "deliver" in hits[0][0].question.lower()
