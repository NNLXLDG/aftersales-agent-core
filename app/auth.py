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

    @property
    def is_customer(self) -> bool:
        return self.role == "customer"


def get_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    """Resolve identity only from the server-side token table."""

    token = credentials.credentials if credentials is not None else ""
    claims: dict[str, tuple[str, str]] = request.app.state.principal_claims
    subject = claims.get(token)
    if subject is None:
        raise unauthorized()
    return Principal(user_id=subject[0], role=subject[1])


def require_customer(principal: Principal = Depends(get_principal)) -> Principal:
    if not principal.is_customer:
        raise forbidden("该接口只对买家角色开放")
    return principal


def require_reviewer(principal: Principal = Depends(get_principal)) -> Principal:
    if not principal.is_reviewer:
        raise forbidden("该接口只对客服审核角色开放")
    return principal
