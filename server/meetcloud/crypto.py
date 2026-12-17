import hashlib
import secrets

from cryptography.fernet import Fernet


def seal(key, text):
    return Fernet(key.encode() if isinstance(key, str) else key).encrypt(text.encode()).decode()


def open_(key, token):
    """Raises cryptography.fernet.InvalidToken if the token was altered or the key is wrong."""
    return Fernet(key.encode() if isinstance(key, str) else key).decrypt(token.encode()).decode()


def token():
    return secrets.token_urlsafe(32)


def hash_token(value):
    return hashlib.sha256(value.encode()).hexdigest()
