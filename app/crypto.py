"""Encryption at rest for personal data.

- Phone numbers are stored encrypted (Fernet: AES-128-CBC + HMAC-SHA256, random IV per value).
- Lookups use a *blind index*: HMAC-SHA256(INDEX_KEY, phone). Equal inputs give equal outputs, so the
  database can find a user, but without INDEX_KEY nobody can turn the index back into a number
  (a plain SHA-256 of a phone number would be brute-forced in minutes).

Run `python -m app.crypto` to print a fresh DATA_KEY and INDEX_KEY for your .env.
"""
import hashlib
import hmac
import secrets
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import String
from sqlalchemy.types import TypeDecorator

from app.config import get_settings


class CryptoConfigError(RuntimeError):
    pass


@lru_cache
def _fernet() -> MultiFernet:
    keys = [k.strip() for k in get_settings().data_key.split(",") if k.strip()]
    if not keys:
        raise CryptoConfigError("DATA_KEY is not set. Generate one with: python -m app.crypto")
    try:
        return MultiFernet([Fernet(k.encode()) for k in keys])
    except ValueError as e:
        raise CryptoConfigError("DATA_KEY is not a valid Fernet key (python -m app.crypto makes one)") from e


def _index_key() -> bytes:
    key = get_settings().index_key
    if not key:
        raise CryptoConfigError("INDEX_KEY is not set. Generate one with: python -m app.crypto")
    return key.encode()


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise CryptoConfigError("Could not decrypt stored data: DATA_KEY is wrong or was rotated out") from e


def blind_index(value: str) -> str:
    return hmac.new(_index_key(), value.encode(), hashlib.sha256).hexdigest()


def reset_key_cache() -> None:
    """For tests that change keys."""
    _fernet.cache_clear()


class EncryptedString(TypeDecorator):
    """A string column that is encrypted on write and decrypted on read."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else encrypt(value)

    def process_result_value(self, value, dialect):
        return None if value is None else decrypt(value)


if __name__ == "__main__":
    print("DATA_KEY=" + Fernet.generate_key().decode())
    print("INDEX_KEY=" + secrets.token_urlsafe(48))
