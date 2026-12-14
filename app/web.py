"""Dashboard, API and webhook routes."""
import hmac
import json
import logging
import uuid
from urllib.parse import quote
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import jobqueue, llm, onboarding, team_chat
from .brain import INTENT_LABEL, NODES, step
from .policy import MODES, mode as policy_mode
from .audit import audit
from .config import SECRET_FIELDS, TOKEN_FIELDS, is_production, settings
from .db import get_db
from .followups import run_follow_ups
from .inbound import InboundEvent, normalize, verify_signature
from .models import FAQ, ChatMessage, Draft, Lead, Message, User, utcnow
from .pipeline import ValidationFailed, make_draft
from .profile import get_profile, load_sample, refresh_embedding, validate_profile
from .sales import products_error
from .reports import summary
from .rules import apply_stage, channel_key, is_follow_up_due
from .ratelimit import login_guard
from .security import get_token, hash_password, mask, new_csrf, set_token, verify_password
from .sender import SendBlocked, send_draft

log = logging.getLogger("web")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).with_name("templates")))
STAGES = ["New", "Contacted", "Interested", "Won", "Lost"]
CHANNEL_ICON = {"whatsapp": "🟢 WhatsApp", "instagram": "📸 Instagram", "messenger": "💬 Messenger",
                "manual": "✍️ Manual"}


def local(dt: datetime | None, tz: str) -> str:
    if not dt:
        return ""
    return dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz or "UTC")).strftime("%d %b %Y, %H:%M")


templates.env.filters["icon"] = lambda p: CHANNEL_ICON.get(p, p)


class NotLoggedIn(Exception):
    pass


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if not user or request.session.get("pw") != user.password_hash[-16:]:
        request.session.pop("uid", None)  # removed login or changed password: log in again
        raise NotLoggedIn()
    return user


async def check_csrf(request: Request):
    if request.method == "POST":
        form = await request.form()
        if not request.session.get("csrf") or form.get("csrf") != request.session.get("csrf"):
            raise HTTPException(400, "Form expired. Go back, refresh the page and try again.")


def render(request: Request, name: str, db: Session, **ctx) -> HTMLResponse:
    if "csrf" not in request.session:
        request.session["csrf"] = new_csrf()
    profile = get_profile(db)
    ctx.update(request=request, csrf=request.session["csrf"], profile=profile, stages=STAGES,
               tz=profile.timezone, local=lambda d: local(d, profile.timezone),
               flash=request.session.pop("flash", None), mock=settings.MOCK_SEND,
               ai=llm.status(), modes=MODES, approval_mode=policy_mode(profile), intent_label=INTENT_LABEL,
               nodes=NODES,
               pending_count=db.query(Draft).filter(Draft.status == "Pending").count(),
               hot_count=db.query(Lead).filter(Lead.buying_signal.is_(True),
                                               Lead.stage.not_in(["Won", "Lost"])).count())
    return templates.TemplateResponse(request, name, ctx)


def go(request: Request, url: str, flash: str | None = None) -> RedirectResponse:
    if flash:
        request.session["flash"] = flash
    return RedirectResponse(url, status_code=303)


MIN_PASSWORD = 10
_DUMMY_HASH = hash_password("timing-equaliser")


# ---------------- health + webhook ----------------
@router.get("/health")
def health():
    """Liveness: the web process answers. Does not touch the database."""
    return {"ok": True, "time": utcnow().isoformat()}


@router.get("/ready")
def ready(request: Request, db: Session = Depends(get_db)):
    """Readiness: database reachable and a queue worker alive. 503 otherwise."""
    from sqlalchemy import text
    checks: dict = {}
    try:
        db.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as e:  # noqa: BLE001
        checks["database"] = f"error: {type(e).__name__}"
    if checks["database"] == "ok":
        in_web = getattr(request.app.state, "worker", None)
        if in_web is not None:
            checks["worker"] = "ok (inside web)" if in_web.alive() else "stopped"
        elif settings.APP_ENV == "test":
            checks["worker"] = "skipped (test)"
        else:
            age = jobqueue.heartbeat_age(db)
            checks["worker"] = ("ok" if age is not None and age <= settings.WORKER_HEARTBEAT_MAX_AGE
                                else f"no heartbeat for {int(age)}s" if age is not None else "never started")
        checks["queue"] = {k: v for k, v in jobqueue.stats(db).items() if k in ("queued", "dead")}
    ok = checks["database"] == "ok" and str(checks.get("worker", "")).startswith(("ok", "skipped"))
    return JSONResponse({"ok": ok, "checks": checks, "time": utcnow().isoformat()},
                        status_code=200 if ok else 503)


@router.get("/webhook")
def webhook_verify(request: Request, db: Session = Depends(get_db)):
    q = request.query_params
    token = get_token(db, "META_VERIFY_TOKEN")
    given = q.get("hub.verify_token") or ""
    if q.get("hub.mode") == "subscribe" and token and hmac.compare_digest(given.encode(), token.encode()):
        return PlainTextResponse(q.get("hub.challenge", ""))
    log.warning("webhook verification refused (wrong or missing verify token)")
    raise HTTPException(403)


@router.post("/webhook")
async def webhook_receive(request: Request, db: Session = Depends(get_db)):
    """Part 1, the gateway: verify the signature on the raw bytes, normalize every platform's
    format into one event type, dedupe, enqueue, and answer Meta at once. The queue worker
    does the rest (jobqueue.py)."""
    raw = await request.body()
    if len(raw) > settings.MAX_BODY_BYTES:
        raise HTTPException(413)
    secret = get_token(db, "META_APP_SECRET")
    if not verify_signature(raw, request.headers.get("X-Hub-Signature-256"), secret):
        log.warning("webhook rejected: %s", "bad or missing X-Hub-Signature-256" if secret
                    else "META_APP_SECRET is not set, so no webhook can be trusted")
        raise HTTPException(403)
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(400, "Body is not JSON.")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Body is not a JSON object.")
    own = {x for x in (get_token(db, "META_PAGE_ID"), get_token(db, "INSTAGRAM_BUSINESS_ACCOUNT_ID")) if x}
    events = normalize(payload, own)
    queued = sum(1 for ev in events if jobqueue.enqueue_event(db, ev) is not None)
    return {"ok": True, "events": len(events), "queued": queued, "duplicates": len(events) - queued}


# ---------------- auth ----------------
def setup_mode() -> str:
    """open (local use) | token (production with SETUP_TOKEN) | closed (production without it)."""
    if not is_production():
        return "open"
    return "token" if settings.SETUP_TOKEN else "closed"


def password_problem(password: str, email: str = "") -> str | None:
    if len(password) < MIN_PASSWORD:
        return f"Password must be at least {MIN_PASSWORD} characters."
    if email and password.lower() == email.lower():
        return "Password must not be your email address."
    return None


def start_session(request: Request, user: User) -> None:
    csrf = request.session.get("csrf")
    request.session.clear()  # new session on login (no session fixation)
    request.session["uid"] = user.id
    request.session["pw"] = user.password_hash[-16:]
    request.session["csrf"] = csrf or new_csrf()


@router.get("/setup")
def setup_page(request: Request, db: Session = Depends(get_db)):
    if db.query(User).count():
        return go(request, "/login")
    return render(request, "setup.html", db, mode=setup_mode(), min_password=MIN_PASSWORD)


@router.post("/setup", dependencies=[Depends(check_csrf)])
def setup_submit(request: Request, email: str = Form(...), password: str = Form(...),
                 setup_token: str = Form(""), db: Session = Depends(get_db)):
    if db.query(User).count():
        return go(request, "/login")
    mode = setup_mode()
    if mode == "closed":
        return go(request, "/setup", "Create the owner account with the command in the deployment guide.")
    if mode == "token" and not hmac.compare_digest(setup_token.strip().encode(), settings.SETUP_TOKEN.encode()):
        log.warning("setup refused: wrong setup token")
        return go(request, "/setup", "Wrong setup code. It is SETUP_TOKEN in your .env file.")
    email = email.strip().lower()
    if problem := password_problem(password, email):
        return go(request, "/setup", problem)
    u = User(email=email, password_hash=hash_password(password))
    db.add(u)
    audit(db, email, "create", "user", None, via="setup page")
    db.commit()
    start_session(request, u)
    return go(request, "/profile", "Welcome! Tell your AI team about your business.")


@router.get("/login")
def login_page(request: Request, db: Session = Depends(get_db)):
    if not db.query(User).count():
        return go(request, "/setup")
    return render(request, "login.html", db)


@router.post("/login", dependencies=[Depends(check_csrf)])
def login_submit(request: Request, email: str = Form(...), password: str = Form(...),
                 db: Session = Depends(get_db)):
    email = email.strip().lower()
    if login_guard.locked(email):
        log.warning("login blocked: too many wrong passwords", extra={"ip": request.client.host if request.client else "-"})
        return go(request, "/login", "Too many wrong passwords. Wait 15 minutes, then try again.")
    u = db.scalar(select(User).where(User.email == email))
    ok = verify_password(password, u.password_hash if u else _DUMMY_HASH) and u is not None
    if not ok:
        login_guard.failed(email)
        log.warning("login failed", extra={"ip": request.client.host if request.client else "-"})
        return go(request, "/login", "Wrong email or password.")
    login_guard.succeeded(email)
    start_session(request, u)
    return go(request, "/")


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return go(request, "/login")


# ---------------- home ----------------
@router.get("/")
def home(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    s = summary(db, days=30)
    hot = db.scalars(select(Lead).where(Lead.stage.not_in(["Won", "Lost"]),
                                        or_(Lead.buying_signal.is_(True), Lead.stage == "Interested"))
                     .order_by(Lead.updated_at.desc()).limit(6)).all()
    chat = db.scalars(select(ChatMessage).order_by(ChatMessage.id.desc()).limit(6)).all()[::-1]
    return render(request, "home.html", db, s=s, hot=hot, chat=chat,
                  errors=validate_profile(get_profile(db)))


# ---------------- inbox + leads ----------------
@router.get("/inbox")
def inbox(request: Request, stage: str = "", channel: str = "", badge: str = "", q: str = "",
          db: Session = Depends(get_db), user: User = Depends(current_user)):
    profile = get_profile(db)
    stmt = select(Lead).order_by(Lead.updated_at.desc())
    if stage:
        stmt = stmt.where(Lead.stage == stage)
    if channel:
        stmt = stmt.where(Lead.platform == channel)
    if badge == "human":
        stmt = stmt.where(Lead.needs_human.is_(True))
    if badge == "hot":
        stmt = stmt.where(Lead.buying_signal.is_(True), Lead.stage.not_in(["Won", "Lost"]))
    if badge.startswith("t-"):
        stmt = stmt.where(Lead.temperature == badge[2:]).order_by(None).order_by(Lead.score.desc())
    if q:
        stmt = stmt.where(or_(Lead.name.ilike(f"%{q}%"),
                              Lead.messages.any(Message.text.ilike(f"%{q}%"))))
    today = datetime.now(ZoneInfo(profile.timezone or "UTC")).date()
    leads = db.scalars(stmt).all()
    rows = [{"lead": lead, "last": lead.messages[-1] if lead.messages else None,
             "due": is_follow_up_due(lead.stage, lead.follow_up_date, today)} for lead in leads]
    if badge == "due":
        rows = [r for r in rows if r["due"]]
    return render(request, "inbox.html", db, rows=rows, f={"stage": stage, "channel": channel,
                                                            "badge": badge, "q": q})


@router.post("/leads/new", dependencies=[Depends(check_csrf)])
def lead_new(request: Request, name: str = Form(...), enquiry: str = Form(...),
             db: Session = Depends(get_db), user: User = Depends(current_user)):
    p = get_profile(db)
    lead = Lead(business_id=p.id, platform="manual", sender_external_id=f"manual-{uuid.uuid4().hex[:8]}",
                name=name.strip(), stage="New", source="manual", last_customer_message_at=utcnow())
    db.add(lead)
    db.add(Message(lead=lead, direction="in", platform="manual", text=enquiry.strip()))
    audit(db, user.email, "create", "lead", None, name=name)
    db.commit()
    return go(request, f"/leads/{lead.id}", "Lead saved.")


def _lead(db: Session, lead_id: int) -> Lead:
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(404)
    return lead


@router.get("/leads/{lead_id}")
def lead_view(request: Request, lead_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    lead = _lead(db, lead_id)
    today = datetime.now(ZoneInfo(get_profile(db).timezone or "UTC")).date()
    return render(request, "lead.html", db, lead=lead, due=is_follow_up_due(lead.stage, lead.follow_up_date, today))


@router.post("/leads/{lead_id}/draft", dependencies=[Depends(check_csrf)])
def lead_draft(request: Request, lead_id: int, task: str = Form(...), db: Session = Depends(get_db),
               user: User = Depends(current_user)):
    lead = _lead(db, lead_id)
    last_in = next((m for m in reversed(lead.messages) if m.direction == "in"), None)
    channel = "manual" if lead.platform == "manual" else channel_key(lead.platform, last_in.kind if last_in else "dm")
    brief = last_in.text if (last_in and task != "follow_up") else ""
    try:
        make_draft(db, lead, task, brief, channel, reply_to_message_id=last_in.id if last_in else None)
    except ValidationFailed as e:
        db.rollback()
        return go(request, f"/leads/{lead_id}", "Can't draft yet: " + "; ".join(e.errors.values()))
    db.commit()
    return go(request, f"/leads/{lead_id}", "Draft added to the review queue.")


@router.post("/leads/{lead_id}/update", dependencies=[Depends(check_csrf)])
def lead_update(request: Request, lead_id: int, stage: str = Form(...), follow_up_date: str = Form(""),
                needs_human: str = Form(""), order_value: str = Form(""), interest: str = Form(""),
                db: Session = Depends(get_db), user: User = Depends(current_user)):
    lead = _lead(db, lead_id)
    if stage not in STAGES:
        raise HTTPException(422, "Unknown stage")
    fu = date.fromisoformat(follow_up_date) if follow_up_date else None
    lead.stage, lead.follow_up_date = stage, apply_stage(stage, fu)
    lead.needs_human = bool(needs_human)
    lead.interest = interest.strip()[:200]
    try:
        lead.order_value = float(order_value) if order_value.strip() else None
    except ValueError:
        return go(request, f"/leads/{lead_id}", "Order value must be a number.")
    if stage in ("Won", "Lost"):
        lead.buying_signal = False
    audit(db, user.email, "update", "lead", lead.id, stage=stage, follow_up=str(lead.follow_up_date))
    db.commit()
    return go(request, f"/leads/{lead_id}", "Lead updated.")


@router.post("/leads/{lead_id}/delete", dependencies=[Depends(check_csrf)])
def lead_delete(request: Request, lead_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    lead = _lead(db, lead_id)
    audit(db, user.email, "delete_data", "lead", lead.id, platform=lead.platform)
    db.delete(lead)
    db.commit()
    return go(request, "/inbox", "Lead and its messages were deleted.")


# ---------------- review queue ----------------
@router.get("/review")
def review(request: Request, status: str = "Pending", db: Session = Depends(get_db),
           user: User = Depends(current_user)):
    drafts = db.scalars(select(Draft).where(Draft.status == status).order_by(Draft.id.desc())).all()
    return render(request, "review.html", db, drafts=drafts, status=status)


def _draft(db: Session, draft_id: int) -> Draft:
    d = db.get(Draft, draft_id)
    if not d:
        raise HTTPException(404)
    return d


@router.post("/drafts/{draft_id}/{action}", dependencies=[Depends(check_csrf)])
async def draft_action(request: Request, draft_id: int, action: str, db: Session = Depends(get_db),
                       user: User = Depends(current_user)):
    form = await request.form()
    d = _draft(db, draft_id)
    back = form.get("back") or "/review"
    msg = ""
    if action == "edit":
        d.text = str(form.get("text", d.text)).strip()
        d.status = "Pending"
        audit(db, user.email, "edit", "draft", d.id)
        msg = "Saved. The draft stays Pending."
    elif action == "decline":
        d.status, d.reviewer, d.reviewed_at = "Declined", user.email, utcnow()
        d.trace_json = step(list(d.trace_json or []), "Z", f"declined by {user.email}")
        audit(db, user.email, "decline", "draft", d.id)
        msg = "Declined."
    elif action == "approve":
        if "text" in form:
            d.text = str(form["text"]).strip()
        d.status, d.reviewer, d.reviewed_at = "Approved", user.email, utcnow()
        d.trace_json = step(list(d.trace_json or []), "L", f"approved by {user.email}")
        audit(db, user.email, "approve", "draft", d.id)
        msg = "Approved." + (" Investigate this enquiry, then reply personally." if d.type == "handoff" else "")
    elif action in ("send", "approve-send"):
        if "text" in form:
            d.text = str(form["text"]).strip()
        d.reviewer, d.reviewed_at = user.email, utcnow()
        d.trace_json = step(list(d.trace_json or []), "L", f"approved by {user.email}")
        audit(db, user.email, "approve", "draft", d.id)
        try:
            send_draft(db, d, user.email, template=str(form.get("template") or "") or None)
            msg = "Sent." if d.status == "Sent" else f"Send failed: {d.error}"
        except SendBlocked as e:
            d.status, d.error = "Approved", str(e)
            msg = f"Not sent: {e}"
    elif action == "mark-sent":
        d.status, d.reviewer, d.reviewed_at = "Sent", user.email, utcnow()
        db.add(Message(lead=d.lead, direction="out", platform=d.lead.platform, text=d.text))
        if d.lead.stage == "New":
            d.lead.stage = "Contacted"
        audit(db, user.email, "mark_sent", "draft", d.id)
        msg = "Marked as sent manually."
    else:
        raise HTTPException(404)
    db.commit()
    return go(request, back, msg)


@router.post("/review/send-safe", dependencies=[Depends(check_csrf)])
def review_send_safe(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Approve and send every Pending reply that is safe to auto-send (FAQ-grounded, no sensitive topic)."""
    sent = blocked = 0
    for d in db.scalars(select(Draft).where(Draft.status == "Pending", Draft.auto_eligible.is_(True),
                                            Draft.type != "handoff")).all():
        d.reviewer, d.reviewed_at = user.email, utcnow()
        d.trace_json = step(list(d.trace_json or []), "L", f"approved in bulk by {user.email}")
        audit(db, user.email, "approve", "draft", d.id, bulk=True)
        try:
            send_draft(db, d, user.email)
            sent += d.status == "Sent"
        except SendBlocked as e:
            d.status, d.error = "Approved", str(e)
            blocked += 1
    db.commit()
    return go(request, "/review", f"Sent {sent} safe repl{'y' if sent == 1 else 'ies'}."
              + (f" {blocked} could not be sent; see Approved." if blocked else ""))


# ---------------- team chat ----------------
@router.get("/chat")
def chat_page(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    msgs = db.scalars(select(ChatMessage).order_by(ChatMessage.id.desc()).limit(80)).all()[::-1]
    return render(request, "chat.html", db, msgs=msgs)


@router.post("/chat", dependencies=[Depends(check_csrf)])
def chat_send(request: Request, text: str = Form(...), db: Session = Depends(get_db),
              user: User = Depends(current_user)):
    if text.strip():
        team_chat.handle(db, text.strip())
    return go(request, "/chat")


@router.post("/follow-ups/run", dependencies=[Depends(check_csrf)])
def follow_ups_run(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    n = run_follow_ups(db)
    return go(request, "/review", f"Drafted {n} follow-up(s).")


# ---------------- profile + FAQs ----------------
@router.get("/profile")
def profile_page(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    p = get_profile(db)
    errors = validate_profile(p)
    if err := products_error(p.products_json or []):
        errors["products"] = err  # shown here only; replies keep working and ignore bad entries
    return render(request, "profile.html", db, errors=errors,
                  hours_text=json.dumps(p.hours_json or {}, indent=1),
                  products_text=json.dumps(p.products_json or [], indent=1, ensure_ascii=False),
                  topics_text=json.dumps(p.sensitive_topics_json or [], indent=1, ensure_ascii=False))


@router.post("/profile", dependencies=[Depends(check_csrf)])
async def profile_save(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    f = await request.form()
    p = get_profile(db)
    try:
        hours = json.loads(str(f.get("hours") or "{}"))
        products = json.loads(str(f.get("products") or "[]"))
        topics = json.loads(str(f.get("sensitive_topics") or "[]"))
        ZoneInfo(str(f.get("timezone") or "UTC"))
    except Exception as e:  # noqa: BLE001
        return go(request, "/profile", f"Could not save: {e}")
    if err := products_error(products):
        return go(request, "/profile", f"Could not save: {err}")
    for k in ("name", "description", "website", "instagram_handle", "tone", "audience", "timezone",
              "outside_hours_message", "customer_agent_name", "order_link"):
        setattr(p, k, str(f.get(k) or "").strip())
    p.customer_agent_name = p.customer_agent_name or "Dada"
    p.hours_json, p.products_json, p.sensitive_topics_json = hours, products, topics
    p.approval_mode = str(f.get("approval_mode") or "review_all")
    if p.approval_mode not in MODES:
        p.approval_mode = "review_all"
    p.auto_send_enabled = p.approval_mode != "review_all"
    p.whatsapp_template = str(f.get("whatsapp_template") or "").strip()[:100]
    p.whatsapp_template_lang = str(f.get("whatsapp_template_lang") or "en").strip()[:10] or "en"
    p.auto_follow_up_enabled = bool(f.get("auto_follow_up_enabled"))
    p.llm_enabled = bool(f.get("llm_enabled"))
    audit(db, user.email, "settings", "business_profile", p.id)
    db.commit()
    errs = validate_profile(p)
    return go(request, "/profile", "Saved." + (" Still needed: " + "; ".join(errs.values()) if errs else ""))


@router.post("/profile/learn", dependencies=[Depends(check_csrf)])
def profile_learn(request: Request, url: str = Form(...), db: Session = Depends(get_db),
                  user: User = Depends(current_user)):
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return _learn(request, db, url)


def _learn(request: Request, db: Session, url: str):
    try:
        prop = onboarding.learn(db, get_profile(db), url)
        db.commit()
        return go(request, "/onboarding#review", f"Read {len(prop['pages'])} page(s): found {len(prop['faqs'])} FAQ(s) "
                  f"and {len(prop['products'])} product(s). Tick what is right, then save.")
    except Exception as e:  # noqa: BLE001
        db.rollback()
        return go(request, "/onboarding", f"Could not read that website: {e}")


@router.post("/profile/sample", dependencies=[Depends(check_csrf)])
def profile_sample(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    load_sample(db)
    db.commit()
    return go(request, "/profile", "Sample bakery data loaded. Replace it with your own.")


@router.post("/faqs", dependencies=[Depends(check_csrf)])
def faq_add(request: Request, question: str = Form(...), answer: str = Form(...), tags: str = Form(""),
            db: Session = Depends(get_db), user: User = Depends(current_user)):
    p = get_profile(db)
    faq = FAQ(question=question.strip(), answer=answer.strip(), tags=tags.strip().lower())
    refresh_embedding(faq)
    p.faqs.append(faq)
    audit(db, user.email, "faq_add", "faq", None, question=question)
    db.commit()
    return go(request, "/profile#faqs", "FAQ added.")


@router.post("/faqs/{faq_id}/{action}", dependencies=[Depends(check_csrf)])
async def faq_action(request: Request, faq_id: int, action: str, db: Session = Depends(get_db),
                     user: User = Depends(current_user)):
    form = await request.form()
    faq = db.get(FAQ, faq_id)
    if not faq:
        raise HTTPException(404)
    if action == "delete":
        db.delete(faq)
    elif action == "edit":
        faq.question = str(form.get("question", faq.question)).strip()
        faq.answer = str(form.get("answer", faq.answer)).strip()
        faq.tags = str(form.get("tags", faq.tags)).strip().lower()
        faq.active = bool(form.get("active"))
        refresh_embedding(faq)
    audit(db, user.email, f"faq_{action}", "faq", faq_id)
    db.commit()
    return go(request, "/profile#faqs", "FAQ updated.")


@router.post("/faqs/from-handoff/{draft_id}", dependencies=[Depends(check_csrf)])
def faq_from_handoff(request: Request, draft_id: int, db: Session = Depends(get_db),
                     user: User = Depends(current_user)):
    d = _draft(db, draft_id)
    return go(request, f"/profile?q={quote(d.brief[:200])}#faqs", "Write the answer, then add it as a FAQ.")


# ---------------- settings: tokens ----------------
@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    rows = []
    for key, label, hint in TOKEN_FIELDS:
        val = get_token(db, key)
        rows.append({"key": key, "label": label, "hint": hint, "set": bool(val),
                     "shown": mask(val) if key in SECRET_FIELDS else val, "secret": key in SECRET_FIELDS})
    base = settings.PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return render(request, "settings.html", db, rows=rows, webhook_url=f"{base}/webhook", cfg=settings)


@router.post("/settings", dependencies=[Depends(check_csrf)])
async def settings_save(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    form = await request.form()
    changed = []
    for key, _, _ in TOKEN_FIELDS:
        val = str(form.get(key) or "").strip()
        if val or form.get(f"clear_{key}"):
            set_token(db, key, "" if form.get(f"clear_{key}") else val)
            changed.append(key)
    audit(db, user.email, "settings", "tokens", None, keys=changed)
    db.commit()
    return go(request, "/settings", f"Saved {len(changed)} value(s)." if changed else "Nothing changed.")


# ---------------- account: password + team logins ----------------
@router.get("/account")
def account_page(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    users = db.scalars(select(User).order_by(User.id)).all()
    return render(request, "account.html", db, me=user, users=users, min_password=MIN_PASSWORD)


@router.post("/account/password", dependencies=[Depends(check_csrf)])
def account_password(request: Request, current: str = Form(...), new: str = Form(...), confirm: str = Form(...),
                     db: Session = Depends(get_db), user: User = Depends(current_user)):
    if not verify_password(current, user.password_hash):
        return go(request, "/account", "Your current password is not right.")
    if new != confirm:
        return go(request, "/account", "The two new passwords are different.")
    if problem := password_problem(new, user.email):
        return go(request, "/account", problem)
    user.password_hash = hash_password(new)
    audit(db, user.email, "password", "user", user.id)
    db.commit()
    request.session["pw"] = user.password_hash[-16:]  # stay logged in here; other devices log out
    return go(request, "/account", "Password changed.")


@router.post("/account/users", dependencies=[Depends(check_csrf)])
def account_add_user(request: Request, email: str = Form(...), password: str = Form(...),
                     db: Session = Depends(get_db), user: User = Depends(current_user)):
    email = email.strip().lower()
    if db.scalar(select(User).where(User.email == email)):
        return go(request, "/account", "That email already has a login.")
    if problem := password_problem(password, email):
        return go(request, "/account", problem)
    db.add(User(email=email, password_hash=hash_password(password)))
    audit(db, user.email, "create", "user", None, email=email)
    db.commit()
    return go(request, "/account", f"Login created for {email}. Give them the password privately.")


@router.post("/account/users/{user_id}/delete", dependencies=[Depends(check_csrf)])
def account_delete_user(request: Request, user_id: int, db: Session = Depends(get_db),
                        user: User = Depends(current_user)):
    if user_id == user.id:
        return go(request, "/account", "You cannot remove your own login.")
    other = db.get(User, user_id)
    if other:
        audit(db, user.email, "delete", "user", user_id, email=other.email)
        db.delete(other)
        db.commit()
    return go(request, "/account", "Login removed.")


# ---------------- simulator ----------------
@router.get("/simulator")
def simulator(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return render(request, "simulator.html", db)


def simulate_event(data: dict, via: str = "simulator") -> InboundEvent:
    platform = data.get("platform", "whatsapp")
    if platform not in ("whatsapp", "instagram", "messenger"):
        raise HTTPException(422, "platform must be whatsapp, instagram or messenger")
    return InboundEvent(platform=platform, kind=data.get("kind", "dm"),
                        sender_id=str(data.get("sender_id") or "sim-user"), sender_name=data.get("name"),
                        text=str(data.get("text") or ""), post_id=data.get("post_id"),
                        platform_message_id=str(data.get("message_id") or f"sim-{uuid.uuid4().hex}"),
                        source=data.get("source", "organic"), raw={"simulated": True, **data}, via=via)


@router.post("/api/simulate")
async def api_simulate(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("application/json"):
        data = await request.json()
    else:
        await check_csrf(request)
        data = dict(await request.form())
    if not str(data.get("text", "")).strip():
        raise HTTPException(422, "text is required")
    # Same path as a real webhook: enqueue, then let the worker run it (inline here, so the
    # simulator can show the result right away).
    job = jobqueue.enqueue_event(db, simulate_event(data))
    if job is None:
        return JSONResponse({"ok": True, "duplicate": True})
    jobqueue.drain(db)
    db.expire_all()
    job = db.get(jobqueue.Job, job.id)
    lead_id = (job.result_json or {}).get("lead_id")
    if job.status != "done" or not lead_id:
        if not ctype.startswith("application/json"):
            return go(request, "/queue", f"Message queued; processing status: {job.status}. {job.last_error or ''}")
        return JSONResponse({"ok": job.status == "done", "job": job.id, "status": job.status,
                             "duplicate": bool((job.result_json or {}).get("duplicate")), "error": job.last_error})
    if not ctype.startswith("application/json"):
        return go(request, f"/leads/{lead_id}", "Simulated message went through the queue and the AI brain.")
    lead = db.get(Lead, lead_id)
    return {"ok": True, "lead_id": lead.id, "job": job.id, "score": lead.score, "temperature": lead.temperature,
            "intent": lead.last_intent, "drafts": [
                {"id": d.id, "type": d.type, "status": d.status, "text": d.text, "generated_by": d.generated_by,
                 "intent": d.intent, "trace": [t["node"] for t in d.trace_json or []]}
                for d in lead.drafts]}


# ---------------- queue ----------------
@router.get("/queue")
def queue_page(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    jobs = db.scalars(select(jobqueue.Job).order_by(jobqueue.Job.id.desc()).limit(100)).all()
    return render(request, "queue.html", db, jobs=jobs, q=jobqueue.stats(db),
                  worker=settings.QUEUE_WORKER and settings.APP_ENV != "test")


@router.post("/queue/{job_id}/retry", dependencies=[Depends(check_csrf)])
def queue_retry(request: Request, job_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    ok = jobqueue.retry(db, job_id)
    if ok:
        jobqueue.drain(db)
    return go(request, "/queue", "Retried." if ok else "Only finished or failed jobs can be retried.")


@router.post("/queue/drain", dependencies=[Depends(check_csrf)])
def queue_drain(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    n = len(jobqueue.drain(db, include_delayed=True))
    return go(request, "/queue", f"Processed {n} job(s).")


# ---------------- onboarding ----------------
@router.get("/onboarding")
def onboarding_page(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    p = get_profile(db)
    channels = {"WhatsApp": bool(get_token(db, "WHATSAPP_ACCESS_TOKEN") and get_token(db, "WHATSAPP_PHONE_NUMBER_ID")),
                "Instagram": bool(get_token(db, "INSTAGRAM_BUSINESS_ACCOUNT_ID")),
                "Messenger": bool(get_token(db, "META_PAGE_ACCESS_TOKEN") and get_token(db, "META_PAGE_ID"))}
    return render(request, "onboarding.html", db, prop=p.onboarding_json or {}, channels=channels,
                  errors=validate_profile(p))


@router.post("/onboarding/learn", dependencies=[Depends(check_csrf)])
def onboarding_learn(request: Request, url: str = Form(...), db: Session = Depends(get_db),
                     user: User = Depends(current_user)):
    return _learn(request, db, url.strip())


@router.post("/onboarding/apply", dependencies=[Depends(check_csrf)])
async def onboarding_apply(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    form = dict(await request.form())
    ch = onboarding.apply(db, get_profile(db), form)
    db.commit()
    return go(request, "/onboarding#live", f"Saved {ch['faqs']} FAQ(s), {ch['products']} product(s)"
              + (f" and {', '.join(ch['fields'])}" if ch["fields"] else "") + ".")


@router.post("/onboarding/go-live", dependencies=[Depends(check_csrf)])
def onboarding_go_live(request: Request, approval_mode: str = Form(...), db: Session = Depends(get_db),
                       user: User = Depends(current_user)):
    p = get_profile(db)
    errs = validate_profile(p)
    if errs:
        return go(request, "/onboarding#live", "Not yet: " + "; ".join(errs.values()))
    p.approval_mode = approval_mode if approval_mode in MODES else "review_all"
    p.auto_send_enabled = p.approval_mode != "review_all"
    audit(db, user.email, "go_live", "business_profile", p.id, mode=p.approval_mode)
    db.commit()
    return go(request, "/", f"{p.customer_agent_name} is live: {MODES[p.approval_mode]}.")


# ---------------- reports ----------------
@router.get("/reports")
def reports(request: Request, days: int = 30, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return render(request, "reports.html", db, s=summary(db, days=days))
