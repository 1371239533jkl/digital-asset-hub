"""M1 当前身份与自助改密（首次强制改密与主动改密共用）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from .. import auth
from ..db import DbConnection, get_db

router = APIRouter(prefix="/api/account", tags=["账号"])


class ChangePasswordInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    oldPassword: str = Field(min_length=1, max_length=128)
    newPassword: str = Field(min_length=1, max_length=128)


@router.get("/me", summary="当前身份（待改密期间也可调用）")
def me(user: dict = Depends(auth.current_user_any), conn: DbConnection = Depends(get_db)):
    return auth.public_user(conn, user)


@router.put("/password", summary="修改密码：保留本机会话，其他设备下线")
def change_password(
    payload: ChangePasswordInput,
    user: dict = Depends(auth.current_user_any),
    conn: DbConnection = Depends(get_db),
):
    auth.change_password(conn, user, payload.oldPassword, payload.newPassword)
    fresh = auth.principal(conn, conn.one("SELECT * FROM users WHERE user_id = ?", (user["user_id"],)))
    return auth.public_user(conn, fresh)
