from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from front_office.db.models import Setting
from front_office.settings import get_settings

# No statement waits forever on a lock (pg_advisory_xact_lock, FOR UPDATE) and no thread waits
# forever on a dead socket. Not idle_in_transaction_session_timeout: the executor holds its
# account lock on an open connection across ESPN calls, and killing that would drop the lock.
CONNECT_ARGS = {
    "connect_timeout": 10,
    # The server side mirrors the keepalives, so a dead client's session (and any session
    # advisory lock it holds, such as the executor's account lock) is dropped within a minute.
    "options": (
        "-c lock_timeout=60s -c tcp_keepalives_idle=30 -c tcp_keepalives_interval=10 "
        "-c tcp_keepalives_count=3 -c tcp_user_timeout=60000"
    ),
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 60000,  # ms; keepalives do not cover a request left unacknowledged
}


@lru_cache
def get_engine() -> Engine:
    return create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        pool_timeout=20,
        connect_args=CONNECT_ARGS,
        future=True,
    )


@lru_cache
def get_control_engine() -> Engine:
    """The worker's own bookkeeping (job claims, lease renewals, completions, reclaims, its
    heartbeat) on a few connections of its own, so GM chats, hub turns and job handlers that
    fill the main pool can never starve a lease renewal or stall the event loop (D59)."""
    return create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        pool_size=3,
        max_overflow=1,
        pool_timeout=10,
        connect_args=CONNECT_ARGS,
        future=True,
    )


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


@lru_cache
def get_control_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_control_engine(), expire_on_commit=False)


@contextmanager
def _scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    with _scope(get_session_factory()) as session:
        yield session


@contextmanager
def control_scope() -> Iterator[Session]:
    with _scope(get_control_session_factory()) as session:
        yield session


def get_setting(session: Session, key: str, default: Any = None) -> Any:
    row = session.get(Setting, key)
    return row.value.get("v", default) if row else default


def set_setting(session: Session, key: str, value: Any) -> None:
    row = session.get(Setting, key)
    if row:
        row.value = {"v": value}
    else:
        session.add(Setting(key=key, value={"v": value}))
    session.flush()


def all_settings(session: Session) -> dict[str, Any]:
    return {row.key: row.value.get("v") for row in session.execute(select(Setting)).scalars()}
