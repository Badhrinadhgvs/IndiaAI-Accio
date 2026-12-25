from __future__ import annotations

import secrets

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import get_settings

_security = HTTPBasic(auto_error=False)


def require_ops_auth(
    credentials: HTTPBasicCredentials | None = Depends(_security),
) -> str:
    """Protect /ops and /api/ops/* with OPS_CONSOLE_PASSWORD via HTTP Basic Auth.

    Any non-empty username is accepted; password must match OPS_CONSOLE_PASSWORD.
    Customer chat (/chat, /api/chat/*) and eval endpoints remain open.
    """
    expected = get_settings().ops_console_password
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ops console password is not configured (set OPS_CONSOLE_PASSWORD)",
        )
    if credentials is None or not credentials.username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="Dellivery Ops Console"'},
        )
    if not secrets.compare_digest(credentials.password, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": 'Basic realm="Dellivery Ops Console"'},
        )
    return credentials.username
