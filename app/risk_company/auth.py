"""Single-user cookie session auth, Double-Submit CSRF protection, and fail-closed ingest token checks."""
import hashlib
import hmac
import secrets
import time
from typing import Optional

from fastapi import Header, HTTPException, Request

from app.core.config import settings

SESSION_COOKIE_NAME = "solo_risk_session"
CSRF_COOKIE_NAME = "solo_risk_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
SESSION_TTL_SECONDS = 7 * 24 * 3600
_DEFAULT_SECRET = "solo-risk-desk-change-me-in-production"
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _effective_secret(secret: Optional[str], password: str = "") -> str:
    if secret is not None:
        return secret
    if settings.secret_key == _DEFAULT_SECRET and password:
        return f"{settings.secret_key}:{password}"
    return settings.secret_key


def _password_digest(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]


def _sign_payload(payload: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def create_session_cookie(password: str, secret: Optional[str] = None) -> str:
    """Create a signed session cookie token bound to password digest."""
    key = _effective_secret(secret, password)
    issued_at = str(int(time.time()))
    digest = _password_digest(password)
    payload = f"{issued_at}.{digest}"
    sig = _sign_payload(payload, key)
    return f"{payload}.{sig}"


def verify_session_token(
    token: Optional[str],
    secret: Optional[str] = None,
    expected_password: Optional[str] = None,
) -> bool:
    """Verify HMAC signature, expiry, and password digest binding."""
    if not token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    issued_at_str, digest, sig = parts
    try:
        issued_at = int(issued_at_str)
    except ValueError:
        return False
    if int(time.time()) - issued_at > SESSION_TTL_SECONDS:
        return False

    target_pwd = settings.desk_password if expected_password is None else expected_password
    if target_pwd and not hmac.compare_digest(digest, _password_digest(target_pwd)):
        return False

    key = _effective_secret(secret, target_pwd)
    expected_sig = _sign_payload(f"{issued_at_str}.{digest}", key)
    return hmac.compare_digest(sig, expected_sig)


def create_csrf_token(session_token: str, secret: Optional[str] = None) -> str:
    """Create a CSRF token cryptographically bound to the active session token."""
    nonce = secrets.token_urlsafe(16)
    session_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()[:16]
    key = _effective_secret(secret, settings.desk_password)
    sig = _sign_payload(f"{nonce}.{session_hash}", key)
    return f"{nonce}.{sig}"


def verify_csrf_token(
    csrf_token: Optional[str],
    session_token: Optional[str],
    secret: Optional[str] = None,
) -> bool:
    """Validate that the provided CSRF token matches and binds to the active session."""
    if not csrf_token or not session_token:
        return False
    parts = csrf_token.split(".")
    if len(parts) != 2:
        return False
    nonce, sig = parts
    if not nonce or not sig:
        return False
    session_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()[:16]
    key = _effective_secret(secret, settings.desk_password)
    expected_sig = _sign_payload(f"{nonce}.{session_hash}", key)
    return hmac.compare_digest(sig, expected_sig)


def verify_desk_session(request: Request) -> None:
    """FastAPI dependency: fail-closed single-user session + CSRF protection."""
    if not settings.desk_password:
        if settings.dev_allow_no_auth:
            return
        raise HTTPException(
            status_code=401,
            detail="工作台未配置访问密码 (DESK_PASSWORD)，已默认启用安全拦截",
        )

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not verify_session_token(token):
        raise HTTPException(status_code=401, detail="需要登录总控台密码")

    if request.method.upper() in _UNSAFE_METHODS:
        csrf_header = request.headers.get(CSRF_HEADER_NAME)
        csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME)
        if (
            not csrf_header
            or not csrf_cookie
            or not hmac.compare_digest(csrf_header, csrf_cookie)
            or not verify_csrf_token(csrf_header, token)
        ):
            raise HTTPException(status_code=403, detail="CSRF 校验失败，请刷新页面后重试")


def verify_ingest_token(
    x_ingest_token: Optional[str] = Header(default=None, alias="X-Ingest-Token"),
    expected_token: Optional[str] = None,
) -> None:
    """Verify X-Ingest-Token header for automated feed push scripts (fail-closed by default)."""
    target = settings.ingest_token if expected_token is None else expected_token
    if not target:
        if expected_token is None and settings.dev_allow_no_auth:
            return
        raise HTTPException(status_code=401, detail="未配置数据推送令牌 (INGEST_TOKEN)，拒绝写入")
    if not x_ingest_token or not hmac.compare_digest(x_ingest_token, target):
        raise HTTPException(status_code=401, detail="无效的数据推送令牌 (X-Ingest-Token)")
