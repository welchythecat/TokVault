"""Authentication: optional email/password and OAuth accounts, API keys, and the
proof-of-work challenge used to protect anonymous submissions.

Archiving never requires an account. Accounts exist for history, collections,
watching and trackers.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db
from .models import ApiKey, User

log = logging.getLogger(__name__)

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt="tokvault-session")


def create_session_token(user_id: str) -> str:
    return _serializer().dumps({"uid": user_id})


def read_session_token(token: str, max_age: int = 60 * 60 * 24 * 30) -> str | None:
    try:
        data = _serializer().loads(token, max_age=max_age)
        return data.get("uid")
    except BadSignature:
        return None


# --------------------------------------------------------------------------- API keys


def generate_api_key() -> tuple[str, str, str]:
    """Return (full_key, prefix, sha256_hash). Only the hash is stored."""
    raw = secrets.token_urlsafe(32)
    full = f"tvk_{raw}"
    return full, full[:12], hashlib.sha256(full.encode("utf-8")).hexdigest()


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- proof of work


@dataclass
class Challenge:
    challenge: str
    difficulty: int
    expires_at: int
    signature: str


def issue_challenge(difficulty: int = 16) -> Challenge:
    """A signed hashcash-style challenge. The client must find a nonce whose
    SHA-256(challenge + nonce) starts with ``difficulty`` zero bits."""
    challenge = secrets.token_urlsafe(16)
    expires_at = int(time.time()) + 900
    payload = f"{challenge}:{difficulty}:{expires_at}"
    signature = hmac.new(get_settings().secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return Challenge(challenge=challenge, difficulty=difficulty, expires_at=expires_at, signature=signature)


def verify_challenge(challenge: str, difficulty: int, expires_at: int, signature: str, nonce: str) -> bool:
    payload = f"{challenge}:{difficulty}:{expires_at}"
    expected = hmac.new(get_settings().secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return False
    if expires_at < int(time.time()):
        return False
    digest = hashlib.sha256(f"{challenge}:{nonce}".encode("utf-8")).digest()
    bits = int.from_bytes(digest, "big")
    return (bits >> (256 - difficulty)) == 0


# --------------------------------------------------------------------------- dependencies


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    """Resolve the signed-in user from the session cookie. Returns None when anonymous."""
    token = request.cookies.get(get_settings().session_cookie_name)
    if not token:
        return None
    user_id = read_session_token(token)
    if not user_id:
        return None
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        return None
    return user


def require_user(user: User | None = Depends(get_current_user)) -> User:
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign in to use this feature.")
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator access required.")
    return user


@dataclass
class ApiCaller:
    """Who is making a request: an API key, a signed-in session, or an anonymous address."""

    user: User | None
    api_key: ApiKey | None
    ip: str

    @property
    def is_authenticated(self) -> bool:
        return self.user is not None

    @property
    def rate_limit_key(self) -> str:
        """Rate-limit bucket. API keys and accounts get their own budget; anonymous
        callers are limited per address."""
        if self.api_key is not None:
            return f"key:{self.api_key.id}"
        if self.user is not None:
            return f"user:{self.user.id}"
        return f"ip:{self.ip}"

    @property
    def api_rate_limit(self) -> int | None:
        """Per-minute limit configured on the API key, if one was used."""
        return self.api_key.rate_limit_per_minute if self.api_key is not None else None


def resolve_caller(request: Request, db: Session) -> ApiCaller:
    """Identify the caller from an API key, then a session cookie, then the address.

    An API key that is present but invalid or revoked is an error, never silently
    anonymous: a client with a stale key should learn about it.
    """
    header = request.headers.get("authorization") or ""
    key = None
    if header.lower().startswith("bearer "):
        key = header[7:].strip()
    if not key:
        key = request.headers.get("x-api-key")
    if key:
        row = db.execute(
            select(ApiKey).where(ApiKey.key_hash == hash_api_key(key), ApiKey.revoked_at.is_(None))
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key.")
        row.last_used_at = datetime.now(timezone.utc)
        db.commit()
        return ApiCaller(user=row.user, api_key=row, ip=client_ip(request))
    return ApiCaller(user=get_current_user(request, db), api_key=None, ip=client_ip(request))


def get_api_caller(request: Request, db: Session = Depends(get_db)) -> ApiCaller:
    """FastAPI dependency: the identified caller (API key, session, or anonymous)."""
    return resolve_caller(request, db)


def get_api_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    """The signed-in user behind a request, or None when anonymous.

    Accepts an API key (``Authorization: Bearer tvk_...`` or ``X-API-Key``) or a session
    cookie, so the browser extension, the PWA and the web app all use the same API.
    """
    return resolve_caller(request, db).user


def client_ip(request: Request) -> str:
    """Client address. ``X-Forwarded-For`` is only honoured when the app is configured
    to trust a proxy (TRUST_PROXY=true), otherwise any client could spoof its address
    and bypass the anonymous rate limit."""
    if get_settings().trust_proxy:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def is_admin_email(email: str) -> bool:
    return email.lower() in {e.lower() for e in get_settings().admin_emails}


# --------------------------------------------------------------------------- OAuth


def oauth_enabled(provider: str) -> bool:
    settings = get_settings()
    if provider == "google":
        return bool(settings.oauth_google_client_id and settings.oauth_google_client_secret)
    if provider == "github":
        return bool(settings.oauth_github_client_id and settings.oauth_github_client_secret)
    return False


def oauth_config(provider: str) -> dict:
    settings = get_settings()
    if provider == "google":
        return {
            "client_id": settings.oauth_google_client_id,
            "client_secret": settings.oauth_google_client_secret,
            "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_url": "https://oauth2.googleapis.com/token",
            "userinfo_url": "https://openidconnect.googleapis.com/v1/userinfo",
            "scope": "openid email profile",
        }
    if provider == "github":
        return {
            "client_id": settings.oauth_github_client_id,
            "client_secret": settings.oauth_github_client_secret,
            "authorize_url": "https://github.com/login/oauth/authorize",
            "token_url": "https://github.com/login/oauth/access_token",
            "userinfo_url": "https://api.github.com/user",
            "scope": "read:user user:email",
        }
    raise ValueError(f"unknown provider {provider}")


def upsert_oauth_user(db: Session, provider: str, subject: str, email: str, display_name: str | None) -> User:
    user = db.execute(
        select(User).where(User.oauth_provider == provider, User.oauth_subject == subject)
    ).scalar_one_or_none()
    if user is None:
        user = db.execute(select(User).where(User.email == email.lower())).scalar_one_or_none()
        if user is not None and user.oauth_provider is None:
            user.oauth_provider = provider
            user.oauth_subject = subject
    if user is None:
        user = User(
            email=email.lower(),
            display_name=display_name,
            oauth_provider=provider,
            oauth_subject=subject,
            is_admin=is_admin_email(email),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    return user


def encode_state(value: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(value).encode("utf-8")).decode("ascii")
    signature = hmac.new(get_settings().secret_key.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def decode_state(value: str) -> dict | None:
    try:
        payload, signature = value.rsplit(".", 1)
    except ValueError:
        return None
    expected = hmac.new(get_settings().secret_key.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except Exception:
        return None
