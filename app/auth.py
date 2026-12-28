from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.errors import forbidden, unauthorized

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: str
    role: str = "customer"

    @property
    def is_reviewer(self) -> bool:
        return self.role == "reviewer"


def get_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    """Resolve the caller from the closed token table held by app state."""
    token = credentials.credentials if credentials is not None else ""
    claims: dict[str, tuple[str, str]] = request.app.state.principal_claims
    subject = claims.get(token)
    if not subject:
        raise unauthorized("请提供有效的 Bearer Token")
    return Principal(user_id=subject[0], role=subject[1])


def require_customer(principal: Principal = Depends(get_principal)) -> Principal:
    return principal


def require_reviewer(principal: Principal = Depends(get_principal)) -> Principal:
    if not principal.is_reviewer:
        raise forbidden("该接口仅客服审核角色可用")
    return principal
