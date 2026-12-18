"""企业素材管理系统后端（FastAPI）。

运行：uvicorn app.main:app --reload --port 8000
文档：http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import logging
import re
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import config, context
from .db import init_db
from .errors import ApiError
from .routers import (
    account,
    accounts,
    admin_tasks,
    assets,
    assistant,
    auth,
    categories,
    compliance,
    duplicates,
    employees,
    library,
    search,
    stats,
    uploads,
)
from .routers import tasks as tasks_router

logger = logging.getLogger("assethub")

TRACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{7,63}$")

# 已迁移到新数据层与 RBAC 的路由；其余模块迁移完成后逐个加入。
ROUTERS = (
    auth.router, account.router, accounts.router, employees.router,
    categories.router, uploads.router, assets.router, library.router, duplicates.router,
    search.router, compliance.router, admin_tasks.router, tasks_router.router,
    stats.router, assistant.router,
)


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="企业素材管理系统 API",
    version="4.0.0",
    description="素材入库、检索、重复与合规检测、任务分发、审计统计与 AI 助手。",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Request id / client IP / user agent go into context vars for the audit writer."""
    request_id = request.headers.get("x-request-id") or ""
    if not TRACE_RE.fullmatch(request_id):
        request_id = uuid.uuid4().hex
    request.state.request_id = request_id
    resets = [
        (context.request_id, context.request_id.set(request_id)),
        (context.client_ip, context.client_ip.set(request.client.host if request.client else "")),
        (context.user_agent, context.user_agent.set(request.headers.get("user-agent", ""))),
    ]
    try:
        length = request.headers.get("content-length") or ""
        is_json = (request.headers.get("content-type") or "").startswith("application/json")
        if is_json and length.isdigit() and int(length) > config.JSON_MAX_BYTES:
            response = _error(413, "PAYLOAD_TOO_LARGE", "JSON 请求体过大")
        else:
            try:
                response = await call_next(request)
            except ApiError as exc:
                response = exc.response()
            except Exception:
                logger.exception("unhandled error rid=%s path=%s", request_id, request.url.path)
                response = _error(500, "INTERNAL_ERROR", "服务暂不可用")
    finally:
        for var, token in resets:
            var.reset(token)
    response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(ApiError)
async def api_error_handler(_: Request, exc: ApiError):
    return exc.response()


@app.exception_handler(RequestValidationError)
async def validation_handler(_: Request, exc: RequestValidationError):
    fields = sorted({".".join(str(part) for part in item.get("loc", ())[1:]) for item in exc.errors()} - {""})
    message = f"请求参数不合法：{'、'.join(fields)}" if fields else "请求参数不合法"
    return _error(400, "VALIDATION_ERROR", message)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_: Request, exc: StarletteHTTPException):
    code = {401: "UNAUTHENTICATED", 403: "FORBIDDEN", 404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(
        exc.status_code, "INTERNAL_ERROR"
    )
    message = "资源不存在" if exc.status_code == 404 else str(exc.detail or "请求失败")
    return _error(exc.status_code, code, message)


@app.get("/health", tags=["系统"], summary="健康检查")
def health():
    return {"status": "ok", "database": config.DB_DRIVER}


for router in ROUTERS:
    app.include_router(router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)
