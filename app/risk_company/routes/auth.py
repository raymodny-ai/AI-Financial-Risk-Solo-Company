"""Authentication and CSRF cookie endpoints."""
import hmac

from fastapi import APIRouter, HTTPException, Request, Response

from app.core.config import settings
from app.risk_company.auth import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    create_csrf_token,
    create_session_cookie,
    verify_session_token,
)
from app.risk_company.schemas import LoginRequest

router = APIRouter()


@router.get("/auth/status")
async def auth_status(request: Request):
    if not settings.desk_password:
        if settings.dev_allow_no_auth:
            return {"auth_required": False, "password_configured": False, "authenticated": True}
        return {"auth_required": True, "password_configured": False, "authenticated": False}
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return {"auth_required": True, "password_configured": True, "authenticated": verify_session_token(token)}


@router.post("/auth/login")
async def auth_login(payload: LoginRequest, response: Response):
    if not settings.desk_password:
        if not settings.dev_allow_no_auth:
            raise HTTPException(status_code=503, detail="系统尚未配置 DESK_PASSWORD，请先在环境变量中设置访问密码")
    elif not hmac.compare_digest(payload.password, settings.desk_password):
        raise HTTPException(status_code=401, detail="密码错误")

    token = create_session_cookie(payload.password or "open")
    csrf_token = create_csrf_token(token)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
        max_age=7 * 24 * 3600,
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        samesite="lax",
        secure=settings.secure_cookies,
        max_age=7 * 24 * 3600,
    )
    return {"authenticated": True, "csrf_token": csrf_token}


@router.post("/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE_NAME)
    response.delete_cookie(CSRF_COOKIE_NAME)
    return {"authenticated": False}
