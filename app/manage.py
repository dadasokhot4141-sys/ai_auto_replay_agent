"""Admin commands. On the server run them inside the web container, for example:

    docker compose exec web python -m app.manage create-owner
    docker compose exec web python -m app.manage reset-password owner@example.com
    docker compose exec web python -m app.manage list-users
    docker compose exec web python -m app.manage check
    docker compose exec web python -m app.manage import-sqlite /app/import/app.db [--all]

Locally (SQLite): python -m app.manage <command>
"""
import argparse
import getpass
import sys

from sqlalchemy import create_engine, inspect, select, text

from . import db as dbmod
from .config import is_production, production_problems, settings


def _ask_password(email: str) -> str:
    from .web import password_problem
    while True:
        pw = getpass.getpass("New password: ")
        if problem := password_problem(pw, email):
            print(problem)
            continue
        if getpass.getpass("Same password again: ") != pw:
            print("The two passwords are different. Try again.")
            continue
        return pw


def create_owner(email: str | None, password: str | None = None) -> None:
    from .audit import audit
    from .models import User
    from .security import hash_password
    from .web import password_problem
    s = dbmod.SessionLocal()
    try:
        email = (email or input("Owner email: ")).strip().lower()
        if s.scalar(select(User).where(User.email == email)):
            raise SystemExit(f"{email} already has a login. Use reset-password instead.")
        if password is not None:
            if problem := password_problem(password, email):
                raise SystemExit(problem)
        else:
            password = _ask_password(email)
        s.add(User(email=email, password_hash=hash_password(password)))
        audit(s, "manage", "create", "user", None, email=email)
        s.commit()
        print(f"Login created for {email}. Open the dashboard and log in.")
    finally:
        s.close()


def reset_password(email: str, password: str | None = None) -> None:
    from .audit import audit
    from .models import User
    from .ratelimit import login_guard
    from .security import hash_password
    from .web import password_problem
    s = dbmod.SessionLocal()
    try:
        u = s.scalar(select(User).where(User.email == email.strip().lower()))
        if not u:
            raise SystemExit(f"No login for {email}. Run list-users to see who exists.")
        if password is not None:
            if problem := password_problem(password, u.email):
                raise SystemExit(problem)
        else:
            password = _ask_password(u.email)
        u.password_hash = hash_password(password)
        audit(s, "manage", "password", "user", u.id)
        s.commit()
        login_guard.succeeded(u.email)
        print(f"Password changed for {u.email}. Every device they were logged in on is logged out.")
    finally:
        s.close()


def list_users() -> None:
    from .models import User
    s = dbmod.SessionLocal()
    try:
        users = s.scalars(select(User).order_by(User.id)).all()
        if not users:
            print("No logins yet. Run: python -m app.manage create-owner")
        for u in users:
            print(f"{u.id:>3}  {u.email}  (since {u.created_at:%Y-%m-%d})")
    finally:
        s.close()


def check() -> int:
    """Print what is set up and what is missing. Exit 1 when production is unsafe."""
    from . import llm
    print(f"APP_ENV={settings.APP_ENV}  database={dbmod.engine.dialect.name}  MOCK_SEND={settings.MOCK_SEND}")
    problems = production_problems() if is_production() else []
    for p in problems:
        print("  PROBLEM:", p)
    try:
        with dbmod.engine.connect() as c:
            c.execute(text("SELECT 1"))
            rev = c.execute(text("SELECT version_num FROM alembic_version")).scalar() \
                if inspect(c).has_table("alembic_version") else "none"
        print(f"  database: reachable, migration {rev}")
    except Exception as e:  # noqa: BLE001
        print(f"  database: NOT reachable ({type(e).__name__}: {e})")
        problems.append("database")
    print(f"  AI: {llm.status()['detail']}")
    s = dbmod.SessionLocal()
    try:
        from .security import get_token
        for key in ("META_APP_SECRET", "META_VERIFY_TOKEN"):
            print(f"  {key}: {'set' if get_token(s, key) else 'empty (paste it on Channels & tokens)'}")
    except Exception:  # noqa: BLE001
        pass
    finally:
        s.close()
    print("OK" if not problems else "Fix the problems above.")
    return 0 if not problems else 1


# Business set-up first; conversations only with --all. Logins and tokens are never copied:
# tokens were encrypted with your computer's key, and the server gets a fresh owner login.
PROFILE_TABLES = ["business_profile", "faq", "setting"]
HISTORY_TABLES = ["lead", "message", "draft", "chat_message", "audit_log"]
APPEND_ONLY = {"chat_message", "audit_log"}


def import_sqlite(path: str, include_history: bool = False) -> None:
    from . import models  # noqa: F401
    src = create_engine(f"sqlite:///{path}")
    if not inspect(src).has_table("business_profile"):
        raise SystemExit(f"{path} does not look like a Dada database.")
    tables = PROFILE_TABLES + (HISTORY_TABLES if include_history else [])
    meta = dbmod.Base.metadata
    with dbmod.engine.begin() as dst:
        # Opening the dashboard creates an empty profile; that one may be replaced.
        named = dst.execute(text("SELECT count(*) FROM business_profile WHERE name <> ''")).scalar()
        faqs = dst.execute(text("SELECT count(*) FROM faq")).scalar()
        if named or faqs:
            raise SystemExit("The server database already has a business profile. Import only into a "
                             "fresh database (before you fill in the Brand page).")
        if include_history and dst.execute(text("SELECT count(*) FROM lead")).scalar():
            raise SystemExit("The server already has conversations; --all would mix them. "
                             "Import without --all, or into a fresh database.")
        dst.execute(text("DELETE FROM business_profile"))
        skipped_tokens = 0
        for name in tables:
            table = meta.tables[name]
            if not inspect(src).has_table(name):
                continue
            src_cols = {c["name"] for c in inspect(src).get_columns(name)}
            # log tables get fresh ids (the server already wrote its own entries)
            cols = [c for c in table.columns if c.name in src_cols
                    and not (name in APPEND_ONLY and c.name == "id")]
            with src.connect() as sc:
                rows = [dict(r._mapping) for r in sc.execute(select(*[table.c[c.name] for c in cols]))]
            if name == "setting":
                before = len(rows)
                rows = [r for r in rows if not str(r["key"]).startswith("token:")
                        and r["key"] not in ("worker_heartbeat",)]
                skipped_tokens = before - len(rows)
            if rows:
                dst.execute(table.insert(), rows)
            print(f"  {name}: {len(rows)} row(s)")
        if dst.dialect.name == "postgresql":  # keep id counters ahead of the copied rows
            for name in tables:
                if "id" in meta.tables[name].c and name not in APPEND_ONLY:
                    dst.execute(text(f"SELECT setval(pg_get_serial_sequence('\"{name}\"', 'id'), "
                                     f"COALESCE((SELECT MAX(id) FROM \"{name}\"), 0) + 1, false)"))
    print("Imported." + (f" {skipped_tokens} saved token(s) were not copied: paste them again on "
                         "Channels & tokens." if skipped_tokens else ""))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.manage", description="Dada admin commands")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create-owner", help="create a login (the first one is the owner)")
    p.add_argument("email", nargs="?")
    p = sub.add_parser("reset-password", help="set a new password for a login")
    p.add_argument("email")
    sub.add_parser("list-users", help="show who can log in")
    sub.add_parser("migrate", help="bring the database schema up to date")
    sub.add_parser("check", help="show what is configured and what is missing")
    p = sub.add_parser("import-sqlite", help="copy your business set-up from a local data/app.db")
    p.add_argument("path")
    p.add_argument("--all", action="store_true", help="also copy leads, messages and drafts")
    a = ap.parse_args(argv)
    if a.cmd == "create-owner":
        create_owner(a.email)
    elif a.cmd == "reset-password":
        reset_password(a.email)
    elif a.cmd == "list-users":
        list_users()
    elif a.cmd == "migrate":
        dbmod.migrate()
        print("Database is up to date.")
    elif a.cmd == "check":
        return check()
    elif a.cmd == "import-sqlite":
        from sqlalchemy.exc import IntegrityError
        try:
            import_sqlite(a.path, a.all)
        except IntegrityError as e:
            raise SystemExit(f"Import stopped and nothing was saved: {e.orig}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
