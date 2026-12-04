"""Optional HTTP Basic Auth helper for the Völundr Web UI."""

from __future__ import annotations

import os
import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

_security = HTTPBasic(auto_error=False)


def get_configured_credentials() -> tuple[str, str] | None:
    """Return `(username, password)` when both `VOLUNDR_WEB_USER` & `VOLUNDR_WEB_PASS` are set."""
    user = os.environ.get("VOLUNDR_WEB_USER", "").strip()
    pwd = os.environ.get("VOLUNDR_WEB_PASS", "").strip()
    if user and pwd:
        return user, pwd
    return None


def is_auth_enabled() -> bool:
    return get_configured_credentials() is not None


def require_web_auth(
    credentials: Annotated[HTTPBasicCredentials | None, Depends(_security)] = None,
) -> None:
    """Enforce HTTP Basic Auth only when both `VOLUNDR_WEB_USER` and `VOLUNDR_WEB_PASS` are configured."""
    configured = get_configured_credentials()
    if configured is None:
        return
    expected_user, expected_pass = configured
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="Volundr"'},
        )
    user_ok = secrets.compare_digest(credentials.username.encode("utf-8"), expected_user.encode("utf-8"))
    pass_ok = secrets.compare_digest(credentials.password.encode("utf-8"), expected_pass.encode("utf-8"))
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": 'Basic realm="Volundr"'},
        )
