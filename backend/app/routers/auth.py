"""M1 登录与退出：用户名或手机号 + 密码，单一入口。"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .. import auth
from ..db import DbConnection, get_db

router = APIRouter(prefix="/api/auth", tags=["认证"])

_PHONE_RE = re.compile(r"(?:\+?86)?(1\d{10})")


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: str = Field(min_length=1, max_length=64, description="用户名或手机号")
    password: str = Field(min_length=1, max_length=128)


def normalize_account(value: str) -> str:
    """手机号允许带空格、短横线或 +86 前缀；其余按用户名原样匹配。"""
    compact = re.sub(r"[\s-]", "", value)
    match = _PHONE_RE.fullmatch(compact)
    return match.group(1) if match else value.strip()


@router.post("/login", summary="账号或手机号登录")
def login(payload: LoginInput, response: Response, conn: DbConnection = Depends(get_db)):
    token, user = auth.login(conn, normalize_account(payload.account), payload.password)
    auth.set_session_cookie(response, token)
    return auth.login_payload(conn, token, user)


@router.post("/logout", status_code=204, summary="退出登录")
def logout(request: Request, conn: DbConnection = Depends(get_db)) -> Response:
    """幂等：会话已失效时同样返回 204 并清除 Cookie。"""
    user = auth.resolve_session(conn, auth.request_token(request))
    if user is not None:
        auth.logout(conn, user)
    response = Response(status_code=204)
    auth.clear_session_cookie(response)
    return response
