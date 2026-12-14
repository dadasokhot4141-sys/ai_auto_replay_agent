import base64
import hashlib
import hmac
import os
import secrets

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from .config import TOKEN_FIELDS, settings


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, dk = stored.split("$")
    except ValueError:
        return False
    new = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 310_000)
    return hmac.compare_digest(new.hex(), dk)


def _fernet() -> Fernet:
    # Production requires FERNET_KEY (checked at start-up). Locally, a key derived from
    # SECRET_KEY keeps the one-command demo working without extra set-up.
    key = settings.FERNET_KEY or base64.urlsafe_b64encode(
        hashlib.sha256(settings.SECRET_KEY.encode()).digest()).decode()
    return Fernet(key.encode())


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode() if value else ""


def decrypt(value: str) -> str:
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        return ""


def new_csrf() -> str:
    return secrets.token_urlsafe(24)


# ---- tokens: dashboard value (encrypted in DB) wins over .env ----
_TOKEN_KEYS = {k for k, _, _ in TOKEN_FIELDS}


def get_token(db: Session | None, key: str) -> str:
    if db is not None and key in _TOKEN_KEYS:
        from .models import Setting
        row = db.get(Setting, f"token:{key}")
        if row and row.value:
            val = decrypt(row.value)
            if val:
                return val
    return str(getattr(settings, key, "") or "")


def set_token(db: Session, key: str, value: str) -> None:
    from .models import Setting
    row = db.get(Setting, f"token:{key}") or Setting(key=f"token:{key}")
    row.value = encrypt(value.strip())
    db.merge(row)


def mask(value: str) -> str:
    if not value:
        return ""
    return value[:4] + "…" + value[-4:] if len(value) > 10 else "••••"
