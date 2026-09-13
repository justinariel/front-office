from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from front_office.db.models import Base
from front_office.settings import normalize_db_url

TEST_URL = normalize_db_url(
    os.environ.get("FO_TEST_DATABASE_URL", "postgresql+psycopg://localhost/front_office_test")
)
# The application's own sessions (session_scope) must hit the test database too.
os.environ["FO_DATABASE_URL"] = TEST_URL
os.environ["FO_SECRET_KEY"] = "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="  # tests never depend on the ambient key
os.environ.setdefault("FO_DISCORD_BOT_TOKEN", "")


@pytest.fixture(scope="session")
def engine():
    eng = create_engine(TEST_URL, future=True)
    try:
        with eng.connect() as c:
            c.execute(text("select 1"))
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"test database unavailable at {TEST_URL}: {type(e).__name__}")
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    """A session inside a transaction that is rolled back after each test."""
    conn = engine.connect()
    trans = conn.begin()
    session = Session(bind=conn, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()
        trans.rollback()
        conn.close()
