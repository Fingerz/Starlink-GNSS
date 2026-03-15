from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass

from .config import Paths


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=64,
    )
    return f"{base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    salt_b64, digest_b64 = stored_hash.split("$", 1)
    salt = base64.b64decode(salt_b64.encode())
    expected = base64.b64decode(digest_b64.encode())
    actual = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=64,
    )
    return hmac.compare_digest(actual, expected)


@dataclass(slots=True)
class AuthBootstrapResult:
    username: str
    generated_password: str | None = None


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(24)


def bootstrap_admin_password(paths: Paths) -> str:
    override = os.environ.get("STARLINK_UI_ADMIN_PASSWORD")
    if override:
        return override

    generated = secrets.token_urlsafe(18)
    if not paths.bootstrap_password_path.exists():
        paths.bootstrap_password_path.write_text(generated, encoding="utf-8")
        os.chmod(paths.bootstrap_password_path, 0o600)
    return generated
