from __future__ import annotations

from typing import Any


class AppError(Exception):
    """A business error that maps to a stable HTTP response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra


def unauthorized(message: str = "请提供有效的 Bearer Token") -> AppError:
    return AppError(401, "unauthorized", message)


def forbidden(message: str = "当前角色无权执行该操作") -> AppError:
    return AppError(403, "forbidden", message)


def not_found(message: str = "资源不存在") -> AppError:
    return AppError(404, "not_found", message)


def conflict(code: str, message: str, **extra: Any) -> AppError:
    return AppError(409, code, message, **extra)


def unprocessable(code: str, message: str, **extra: Any) -> AppError:
    return AppError(422, code, message, **extra)


def payload_too_large(code: str, message: str, **extra: Any) -> AppError:
    return AppError(413, code, message, **extra)


def stale_revision(current_revision: int, current_status: str) -> AppError:
    return conflict(
        "stale_revision",
        "申请内容或状态已变化，请刷新后基于最新版本重试",
        current_revision=current_revision,
        current_status=current_status,
    )
