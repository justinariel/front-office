import pytest

from front_office.secrets_store import (
    Vault,
    VaultError,
    espn_cookies,
    get_secret,
    put_secret,
    set_espn_cookies,
)


def test_round_trip_without_db():
    v = Vault(Vault.generate_key())
    assert v.decrypt(v.encrypt("hello")) == "hello"


def test_wrong_key_fails():
    a, b = Vault(Vault.generate_key()), Vault(Vault.generate_key())
    with pytest.raises(VaultError):
        b.decrypt(a.encrypt("x"))


def test_missing_key_is_a_clear_error():
    with pytest.raises(VaultError):
        Vault(None)


def test_secrets_in_db(db):
    v = Vault(Vault.generate_key())
    put_secret(db, v, "k", "v1")
    put_secret(db, v, "k", "v2")
    assert get_secret(db, v, "k") == "v2"
    assert get_secret(db, v, "missing") is None


def test_espn_cookies_normalize_swid_and_create_account(db):
    v = Vault(Vault.generate_key())
    set_espn_cookies(db, v, "main", "AEB" + "x" * 60, "abcd-1234")
    cookies = espn_cookies(db, v, "main")
    assert cookies["SWID"] == "{abcd-1234}"
    assert cookies["espn_s2"].startswith("AEB")
