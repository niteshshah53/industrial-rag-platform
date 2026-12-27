"""
API key authentication.

Authentication is off by default so the project runs locally without setup.
It is switched on by setting API_KEY, and Settings refuses to start in
production without one.

Clients send the key in either header:
    X-API-Key: <key>
    Authorization: Bearer <key>     (the form Prometheus uses for scraping)
"""

import secrets
from typing import Annotated

from fastapi import Depends, Request

from app.core.config import Settings, get_settings
from app.core.exceptions import AuthenticationError


def require_api_key(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """Reject the request unless it carries the configured API key."""
    if not settings.api_key:
        return

    supplied = request.headers.get("X-API-Key", "")
    if not supplied:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        supplied = token if scheme.lower() == "bearer" else ""

    # compare_digest takes the same time wherever the strings differ, so the
    # response time does not reveal how much of a guessed key was correct.
    if not secrets.compare_digest(supplied.encode(), settings.api_key.encode()):
        raise AuthenticationError()
