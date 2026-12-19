import time

from _phones import SYNTHETIC_PHONE
from herald.security.crypto import SecretBox, hash_phone, sign_media_token, verify_media_token


def test_secret_box_round_trip() -> None:
    box = SecretBox("test-secret")
    ciphertext = box.encrypt(SYNTHETIC_PHONE)
    assert ciphertext != SYNTHETIC_PHONE.encode()
    assert box.decrypt(ciphertext) == SYNTHETIC_PHONE


def test_hash_phone_is_deterministic_and_keyed() -> None:
    phone = SYNTHETIC_PHONE
    assert hash_phone(phone, "one") == hash_phone(phone, "one")
    assert hash_phone(phone, "one") != hash_phone(phone, "two")
    assert len(hash_phone(phone, "one")) == 64


def test_media_token_round_trip_and_expiry() -> None:
    token = sign_media_token("asset-1", "test-secret", ttl_seconds=30)
    assert verify_media_token("asset-1", token, "test-secret")
    assert not verify_media_token("other", token, "test-secret")
    assert not verify_media_token("asset-1", token, "wrong")
    assert not verify_media_token("asset-1", token, "test-secret", now=int(time.time()) + 31)


def test_malformed_media_token_rejected() -> None:
    assert not verify_media_token("asset-1", "malformed", "test-secret")
