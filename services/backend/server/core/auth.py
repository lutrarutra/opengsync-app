import datetime as dt
from urllib.parse import urlsplit

from fastapi import Request, Response
from starlette.datastructures import URL
from pydantic import BaseModel
from fastapi.security import OAuth2PasswordBearer
from opengsync_db import categories as C, models

from . import secrets


class AuthResponse(BaseModel):
    id: int
    username: str
    role: C.UserRole

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")
optional_oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)

ACCOUNT_DEACTIVATED_MSG = "Account is deactivated. Please contact us to activate your account."

REDIRECT_PARAM = "redirect"
_MAX_REDIRECT_LENGTH = 2048
# Not pages to land on after signing in: the auth pages themselves (a loop) and HTMX/API endpoints.
_NO_REDIRECT_PREFIXES = ("/auth/", "/htmx/", "/api/")


def safe_redirect(target: str | None) -> str | None:
    """`target` if it is a page path of the app (``/pools/3?tab=x``), else None.

    The path is relative to the app, without the reverse proxy prefix (see `redirect_url`).
    The redirect query parameter is user input: only a local path is accepted, never an
    absolute or scheme-relative URL (``//evil.example``), so it cannot send a user off-site.
    """
    if not target or len(target) > _MAX_REDIRECT_LENGTH:
        return None
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in target):
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return None
    path = parts.path.rstrip("/") + "/"
    if any(path.startswith(prefix) for prefix in _NO_REDIRECT_PREFIXES):
        return None
    return target


def _root_path(request: Request) -> str:
    return request.scope.get("root_path", "").rstrip("/")


def request_page(request: Request) -> str | None:
    """App path and query of the page the user is on, to return to after signing in.

    For HTMX requests that is the page in the browser (HX-Current-URL), else the request
    itself if it is a GET; None when there is no such page.
    """
    if request.headers.get("HX-Request") == "true":
        if not (current := request.headers.get("HX-Current-URL")):
            return None
        parts = urlsplit(current)
        path = parts.path
        # The browser URL carries the proxy prefix; the app path does not.
        if (root := _root_path(request)) and (path == root or path.startswith(root + "/")):
            path = path[len(root):] or "/"
        page = path + (f"?{parts.query}" if parts.query else "")
    elif request.method == "GET":
        page = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    else:
        return None
    return safe_redirect(page)


def redirect_url(request: Request, target: str | None, default: str = "dashboard") -> URL:
    """Where to send the user after signing in: `target` if it is a safe app path, else `default`."""
    if (page := safe_redirect(target)) is None:
        return request.url_for(default)
    # Relative, so the redirect stays on the host the browser is on.
    return URL(_root_path(request) + page)


def login_rejection(user: models.User) -> str | None:
    """Return why `user` may not log in, or None if they may.

    Shared by password and passkey login. A temporary (admin-started) account is
    deactivated on its first own login attempt.
    """
    if user.role == C.UserRole.DEACTIVATED:
        return ACCOUNT_DEACTIVATED_MSG

    if user.role == C.UserRole.TEMPORARY:
        user.role = C.UserRole.DEACTIVATED
        return ACCOUNT_DEACTIVATED_MSG

    return None


def record_login(user: models.User) -> None:
    """Stamp a successful login; the worker deactivates users who stop logging in."""
    user.last_login = dt.datetime.now(dt.timezone.utc)


def set_role(user: models.User, role: C.UserRole) -> None:
    """Change `user`'s role. Reactivating restarts the inactivity window, otherwise the nightly
    job would deactivate the user again before they get a chance to log in.
    """
    if user.role == C.UserRole.DEACTIVATED and role != C.UserRole.DEACTIVATED:
        record_login(user)
    user.role = role


def set_login_cookie(response: Response, user: models.User) -> None:
    response.set_cookie(
        key="access_token",
        value=secrets.create_login_token(user),
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 7,  # 7 days
    )
