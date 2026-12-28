from __future__ import annotations


class AppError(Exception):
    """An expected gateway/domain error, rendered as JSON by FastAPI."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def bad_request(code: str, message: str) -> AppError:
    return AppError(400, code, message)


def unauthorized(message: str = "缺少或无效的访问令牌") -> AppError:
    return AppError(401, "unauthorized", message)


def forbidden(message: str = "无权执行该操作") -> AppError:
    return AppError(403, "forbidden", message)


def not_found(code: str = "not_found", message: str = "资源不存在") -> AppError:
    return AppError(404, code, message)


def conflict(code: str, message: str) -> AppError:
    return AppError(409, code, message)


class AgentFailure(Exception):
    """Raised when the Codex/app-server backend cannot produce a decision."""
