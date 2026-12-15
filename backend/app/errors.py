"""Uniform error envelope: {"error": {"code": "...", "message": "..."}}."""

from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status_code,
            content={"error": {"code": self.code, "message": self.message}},
        )


def bad_request(message: str = "请求参数不合法", code: str = "VALIDATION_ERROR") -> ApiError:
    return ApiError(400, code, message)


def unauthorized(message: str = "请先登录", code: str = "UNAUTHENTICATED") -> ApiError:
    return ApiError(401, code, message)


def forbidden(message: str = "权限不足", code: str = "FORBIDDEN") -> ApiError:
    return ApiError(403, code, message)


def not_found(message: str = "资源不存在", code: str = "NOT_FOUND") -> ApiError:
    return ApiError(404, code, message)


def conflict(message: str = "请求冲突", code: str = "REQUEST_CONFLICT") -> ApiError:
    return ApiError(409, code, message)


def too_large(message: str = "文件超出允许大小", code: str = "FILE_TOO_LARGE") -> ApiError:
    return ApiError(413, code, message)


def unsupported_preview(message: str = "该文件不支持在线预览") -> ApiError:
    return ApiError(415, "PREVIEW_UNSUPPORTED", message)


def unavailable(message: str = "文件读取暂不可用", code: str = "STORAGE_UNAVAILABLE") -> ApiError:
    return ApiError(503, code, message)
