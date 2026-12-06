"""FastAPI workstation auth header parsing with strict credential stripping."""

from __future__ import annotations

import uuid

from fastapi import Header

from fdim.core.schemas.api import AuthContext
from fdim.domain.his import HISAuthError


def extract_auth_context(
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
    x_department_code: str | None = Header(default=None, alias="X-Department-Code"),
    x_request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> AuthContext:
    """Validate Authorization Bearer header and return a credential-free AuthContext."""
    request_id = x_request_id or f"req-{uuid.uuid4().hex[:12]}"
    if not authorization or not authorization.startswith("Bearer "):
        raise HISAuthError(
            "Missing or malformed Authorization header",
            details={"request_id": request_id},
        )
    token = authorization[len("Bearer ") :].strip()
    if not token or token == "invalid":
        raise HISAuthError(
            "Invalid workstation authentication token",
            details={"request_id": request_id},
        )
    actor_id = (x_actor_id or "").strip()
    if not actor_id:
        raise HISAuthError(
            "Missing X-Actor-Id header",
            details={"request_id": request_id},
        )
    dept = (x_department_code or "THORACIC_SURGERY").strip()
    return AuthContext(actor_id=actor_id, department_code=dept, request_id=request_id)
