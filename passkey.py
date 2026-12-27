"""Вход по отпечатку (WebAuthn). База не нужна: публичный ключ хранится в браузере и подписан сервером."""
import base64
import hashlib
import hmac
import json
import secrets
import time

from webauthn import verify_authentication_response, verify_registration_response

CHALLENGES = {}  # challenge -> (действует до, вид)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_challenge(kind: str) -> str:
    now = time.time()
    for key in [k for k, (until, _) in CHALLENGES.items() if until < now]:
        del CHALLENGES[key]
    while len(CHALLENGES) >= 200:
        del CHALLENGES[next(iter(CHALLENGES))]
    challenge = b64(secrets.token_bytes(32))
    CHALLENGES[challenge] = (now + 120, kind)
    return challenge


def take_challenge(challenge, kind: str) -> bytes:
    until, saved = CHALLENGES.pop(str(challenge), (0, None))
    if saved != kind or until < time.time():
        raise ValueError("challenge")
    return unb64(challenge)


def seal(key: bytes, public_key: bytes) -> str:
    body = b64(public_key)
    return body + "." + hmac.new(key, b"passkey:" + body.encode(), hashlib.sha256).hexdigest()


def unseal(key: bytes, blob: str) -> bytes:
    body, _, signature = str(blob).partition(".")
    expected = hmac.new(key, b"passkey:" + body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        raise ValueError("passkey")
    return unb64(body)


def register(key: bytes, data: dict, host: str, uid: str, version: int) -> str:
    result = verify_registration_response(
        credential=data["credential"], expected_challenge=take_challenge(data["challenge"], "register:" + uid),
        expected_rp_id=host.split(":")[0], expected_origin="https://" + host, require_user_verification=True)
    # id входит в подписанные данные, чтобы его нельзя было подменить
    return seal(key, json.dumps([b64(result.credential_id), b64(result.credential_public_key), uid, version]).encode())


def login(key: bytes, data: dict, host: str):
    """(id аккаунта, версия пароля)."""
    credential_id, public_key, *account = json.loads(unseal(key, data["passkey"]))
    if data["credential"]["id"] != credential_id:
        raise ValueError("id")
    verify_authentication_response(
        credential=data["credential"], expected_challenge=take_challenge(data["challenge"], "login"),
        expected_rp_id=host.split(":")[0], expected_origin="https://" + host,
        credential_public_key=unb64(public_key), credential_current_sign_count=0,
        require_user_verification=True)
    # отпечаток, добавленный до аккаунтов, принадлежит владельцу
    return tuple(account) if account else ("owner", 0)
