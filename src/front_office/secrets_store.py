"""Encrypted secrets in Postgres. The Fernet key exists only in the environment."""

from __future__ import annotations

from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from front_office.db.models import EspnAccount, Secret
from front_office.redaction import register_secret


class VaultError(RuntimeError):
    pass


class Vault:
    def __init__(self, key: str | None):
        if not key:
            raise VaultError("FO_SECRET_KEY is not set. Generate one with `fo keygen`.")
        try:
            self._f = Fernet(key.encode() if isinstance(key, str) else key)
        except (ValueError, TypeError) as e:
            raise VaultError("FO_SECRET_KEY is not a valid Fernet key") from e

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode()

    def encrypt(self, value: str) -> str:
        return self._f.encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._f.decrypt(token.encode()).decode()
        except InvalidToken as e:
            raise VaultError("secret cannot be decrypted with this FO_SECRET_KEY") from e


def put_secret(session: Session, vault: Vault, name: str, value: str) -> None:
    register_secret(value)
    row = session.execute(select(Secret).where(Secret.name == name)).scalar_one_or_none()
    if row:
        row.value_enc = vault.encrypt(value)
    else:
        session.add(Secret(name=name, value_enc=vault.encrypt(value)))
    session.flush()


def get_secret(session: Session, vault: Vault, name: str) -> str | None:
    row = session.execute(select(Secret).where(Secret.name == name)).scalar_one_or_none()
    if not row:
        return None
    value = vault.decrypt(row.value_enc)
    register_secret(value)
    return value


def list_secret_names(session: Session) -> list[str]:
    return [r for r in session.execute(select(Secret.name).order_by(Secret.name)).scalars()]


# ---- ESPN accounts ---------------------------------------------------------


def espn_secret_names(account: str) -> tuple[str, str]:
    return f"espn:{account}:espn_s2", f"espn:{account}:SWID"


def set_espn_cookies(session: Session, vault: Vault, account: str, espn_s2: str, swid: str) -> None:
    if not swid.startswith("{"):
        swid = "{" + swid.strip("{}") + "}"
    s2_name, swid_name = espn_secret_names(account)
    put_secret(session, vault, s2_name, espn_s2.strip())
    put_secret(session, vault, swid_name, swid.strip())
    row = session.execute(
        select(EspnAccount).where(EspnAccount.name == account)
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if row:
        row.cookie_first_seen_at = now
        row.last_error = None
    else:
        session.add(
            EspnAccount(name=account, secret_ref=f"espn:{account}", cookie_first_seen_at=now)
        )
    session.flush()


def espn_cookies(session: Session, vault: Vault, account: str) -> dict[str, str]:
    s2_name, swid_name = espn_secret_names(account)
    s2 = get_secret(session, vault, s2_name)
    swid = get_secret(session, vault, swid_name)
    if not s2 or not swid:
        raise VaultError(
            f"no ESPN cookies stored for account {account!r}; "
            f"run `fo secrets set-espn --account {account}`"
        )
    return {"espn_s2": s2, "SWID": swid}
