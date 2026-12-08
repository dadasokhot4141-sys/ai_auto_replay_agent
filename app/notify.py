"""Owner alerts: recorded in the dashboard (team chat) and emailed when SMTP_URL is set."""
import logging
import smtplib
from email.message import EmailMessage
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from .config import settings
from .models import ChatMessage

log = logging.getLogger("notify")


def alert_owner(db: Session, subject: str, body: str) -> None:
    db.add(ChatMessage(role="system", text=f"🔔 {subject}\n{body}"))
    if settings.SMTP_URL and settings.OWNER_ALERT_EMAIL:
        try:  # SMTP_URL like smtp://user:pass@host:587
            u = urlparse(settings.SMTP_URL)
            msg = EmailMessage()
            msg["Subject"], msg["To"] = subject, settings.OWNER_ALERT_EMAIL
            msg["From"] = u.username or settings.OWNER_ALERT_EMAIL
            msg.set_content(body)
            with smtplib.SMTP(u.hostname, u.port or 587, timeout=10) as s:
                s.starttls()
                if u.username:
                    s.login(u.username, u.password or "")
                s.send_message(msg)
        except Exception as e:  # noqa: BLE001
            log.warning("alert email failed: %s", e)
