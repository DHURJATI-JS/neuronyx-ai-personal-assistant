"""Single-user credential check against the values stored in `.env`."""

from __future__ import annotations

import hmac

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from ..config import Settings

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_credentials(settings: Settings, username: str, password: str) -> bool:
    """Constant-time-ish comparison of both fields; never short-circuits on the username."""
    user_ok = hmac.compare_digest(username.strip().lower().encode(), settings.admin_username.strip().lower().encode())
    pass_ok = False
    if settings.admin_password_hash:
        try:
            pass_ok = _hasher.verify(settings.admin_password_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            pass_ok = False
    elif settings.admin_password is not None:
        expected = settings.admin_password.get_secret_value()
        pass_ok = bool(expected) and hmac.compare_digest(password.encode(), expected.encode())
    return user_ok and pass_ok
