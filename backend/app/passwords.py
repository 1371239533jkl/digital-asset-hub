"""PBKDF2-SHA256 password hashing (``pbkdf2_sha256$iterations$salt$digest``)."""

import hashlib
import hmac
import secrets

PBKDF2_ITERATIONS = 210_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algorithm, iterations, salt, expected = stored.split("$", 3)
        rounds = int(iterations)
    except ValueError:
        return False
    if algorithm != "pbkdf2_sha256":
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), rounds)
    return hmac.compare_digest(digest.hex(), expected)


def check_strength(password: str, min_length: int) -> str | None:
    """Return a user-facing reason when the password is too weak, else None."""
    if len(password) < min_length:
        return f"密码至少 {min_length} 位"
    if len(password) > 64:
        return "密码不能超过 64 位"
    kinds = sum(
        (
            any(ch.isdigit() for ch in password),
            any(ch.isalpha() for ch in password),
            any(not ch.isalnum() for ch in password),
        )
    )
    if kinds < 2:
        return "密码需同时包含字母、数字、符号中的至少两类"
    return None
