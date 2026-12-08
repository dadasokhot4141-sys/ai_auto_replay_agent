"""Approval & send policy (workflow part 5): which drafts may go out without the owner.

Modes (BusinessProfile.approval_mode):
  review_all  every reply waits in the review queue (default)
  auto_safe   FAQ answers, greetings and holding replies go out instantly
  full_auto   every safe reply goes out instantly, including prices and order replies
Handoff notes are never sent, and drafts touching a sensitive topic (complaints, refunds,
allergies, ...) always wait for the owner, whatever the mode.
"""
MODES = {
    "review_all": "Review every reply",
    "auto_safe": "Auto-send safe replies (FAQ answers, greetings)",
    "full_auto": "Full auto (also prices and orders)",
}
AUTO_INTENTS = {"auto_safe": {"question", "chitchat"},
                "full_auto": {"question", "chitchat", "price", "buy"}}
HOLDING_INTENTS = {"complaint", "refund", "unknown", "question", "price", "buy", ""}


def mode(profile) -> str:
    m = getattr(profile, "approval_mode", "") or "review_all"
    return m if m in MODES else "review_all"


def decide(profile, draft) -> tuple[bool, str]:
    """(auto_send, reason)."""
    if draft.type == "handoff":
        return False, "internal note for you, never sent to the customer"
    if draft.type == "follow_up":
        return (bool(profile.auto_follow_up_enabled),
                "auto follow-ups are " + ("ON" if profile.auto_follow_up_enabled else "OFF"))
    if not draft.auto_eligible:
        return False, "touches a sensitive topic, you approve it"
    m = mode(profile)
    if m == "review_all":
        return False, "approval mode is Review every reply"
    if draft.brief == "outside-hours" or (draft.generated_by == "rule" and draft.intent in HOLDING_INTENTS
                                          and "team member will get back" in (draft.text or "")):
        return True, "holding reply, safe to send"
    if draft.intent in AUTO_INTENTS[m]:
        return True, f"{draft.intent} reply grounded in your data ({MODES[m]})"
    return False, f"{draft.intent or 'this'} replies need your approval in mode {MODES[m]}"
