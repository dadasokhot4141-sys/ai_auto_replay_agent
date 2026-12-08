from sqlalchemy import select

from app.demo import DEMO_EMAIL, seed
from app.models import Draft, Lead, User


def test_demo_seed_is_idempotent(db):
    first = seed(reset=True)
    assert first["messages"] == 8
    again = seed()
    assert again["messages"] == 0
    db.expire_all()
    assert db.scalar(select(User).where(User.email == DEMO_EMAIL))
    leads = db.scalars(select(Lead)).all()
    assert len(leads) == 8
    assert any(l.needs_human for l in leads)
    assert any(l.buying_signal for l in leads)
    assert any(l.stage == "Interested" for l in leads)
    assert db.scalars(select(Draft).where(Draft.status == "Pending")).first()
    assert db.scalars(select(Draft).where(Draft.type == "handoff")).first()
    assert db.scalars(select(Draft).where(Draft.type == "follow_up")).first()
