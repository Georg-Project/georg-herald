import base64
import hashlib
import hmac
import time
from dataclasses import dataclass

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def _fernet_key(secret_key: str) -> bytes:
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"herald-fernet-v1",
        info=b"credentials-and-pii",
    ).derive(secret_key.encode("utf-8"))
    return base64.urlsafe_b64encode(material)


@dataclass(frozen=True)
class SecretBox:
    """Authenticated symmetric encryption for credentials and phone numbers at rest."""

    secret_key: str

    @property
    def _fernet(self) -> Fernet:
        return Fernet(_fernet_key(self.secret_key))

    def encrypt(self, plaintext: str) -> bytes:
        return self._fernet.encrypt(plaintext.encode("utf-8"))

    def decrypt(self, ciphertext: bytes) -> str:
        return self._fernet.decrypt(ciphertext).decode("utf-8")


def hash_phone(phone_e164: str, secret_key: str) -> str:
    """Return a deterministic, non-reversible phone hash for DNC and deduplication."""
    digest = hmac.new(
        secret_key.encode("utf-8"), phone_e164.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return digest


def _media_signature(expires_at: int, media_id: str, secret_key: str) -> str:
    payload = f"{media_id}:{expires_at}".encode()
    return hmac.new(secret_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def sign_media_token(media_id: str, secret_key: str, ttl_seconds: int = 300) -> str:
    expires_at = int(time.time()) + ttl_seconds
    signature = _media_signature(expires_at, media_id, secret_key)
    return f"{expires_at}.{signature}"


def verify_media_token(media_id: str, token: str, secret_key: str, now: int | None = None) -> bool:
    try:
        expires_text, signature = token.split(".", 1)
        expires_at = int(expires_text)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if current > expires_at:
        return False
    expected = _media_signature(expires_at, media_id, secret_key)
    return hmac.compare_digest(signature, expected)
