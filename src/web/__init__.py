"""Optional FastAPI Web UI for Völundr (isolated in `requirements-web.txt`)."""

from __future__ import annotations

from src.web.server import create_app, launch_web

__all__ = ["create_app", "launch_web"]
