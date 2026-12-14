import os

os.environ.update(APP_ENV="test", DATABASE_URL=os.environ.get("TEST_DATABASE_URL", "sqlite://"), LLM_PROVIDER="none", MOCK_SEND="true",
                  META_APP_SECRET="test-secret", META_VERIFY_TOKEN="verify-me")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.db import Base  # noqa: E402
from app.profile import load_sample  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_limits():
    from app.ratelimit import limiter, login_guard
    limiter.reset()
    login_guard.reset()
    yield


@pytest.fixture()
def db():
    from app import models  # noqa: F401
    Base.metadata.drop_all(dbmod.engine)
    Base.metadata.create_all(dbmod.engine)
    s = dbmod.SessionLocal()
    yield s
    s.close()


@pytest.fixture()
def sample(db):
    p = load_sample(db)
    db.commit()
    return p


@pytest.fixture()
def client(db):
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def auth(client, sample):
    import re
    page = client.get("/setup").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/setup", data={"email": "owner@example.com", "password": "password123", "csrf": token},
                    follow_redirects=False)
    assert r.status_code == 303
    client.csrf = token
    return client
