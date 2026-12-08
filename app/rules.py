"""Pure business rules: easy to unit test, no I/O."""
from datetime import date, datetime, timedelta, timezone

CLOSED_STAGES = {"Won", "Lost"}
CHANNEL_LIMITS = {"whatsapp": 600, "messenger": 600, "instagram_dm": 500, "instagram_comment": 200}


def apply_stage(stage: str, follow_up: date | None) -> date | None:
    """Won/Lost clears the follow-up date; otherwise keep the selected date."""
    return None if stage in CLOSED_STAGES else follow_up


def is_follow_up_due(stage: str, follow_up: date | None, today: date) -> bool:
    return stage not in CLOSED_STAGES and follow_up is not None and today >= follow_up


def within_whatsapp_window(last_customer_at: datetime | None, now: datetime | None = None) -> bool:
    if last_customer_at is None:
        return False
    now = now or datetime.now(timezone.utc)
    return now - last_customer_at <= timedelta(hours=24)


def detect_sensitive(text: str, topics: list[dict]) -> set[str]:
    t = text.lower()
    return {tp["topic"] for tp in topics
            if any(k.lower() in t for k in tp.get("keywords", [tp["topic"]]))}


def topics_covered(sensitive: set[str], matched_faqs: list[dict]) -> bool:
    tags = {tag.strip().lower() for f in matched_faqs for tag in f.get("tags", "").split(",")}
    return sensitive <= tags


def first_name(name: str | None) -> str:
    return (name or "").strip().split(" ")[0] if name and name.strip() else "there"


def channel_key(platform: str, kind: str = "dm") -> str:
    if platform == "instagram":
        return "instagram_comment" if kind == "comment" else "instagram_dm"
    return platform if platform in CHANNEL_LIMITS else "whatsapp"


def trim(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    for sep in (". ", "! ", "? "):
        i = cut.rfind(sep)
        if i > limit * 0.5:
            return cut[: i + 1]
    return cut.rsplit(" ", 1)[0] + "…"


def is_open(hours: dict, local_dt: datetime) -> bool:
    day = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][local_dt.weekday()]
    span = (hours or {}).get(day)
    if not span:
        return False
    hm = local_dt.strftime("%H:%M")
    return span[0] <= hm < span[1]
