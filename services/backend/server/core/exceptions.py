from pathlib import Path
from typing import TYPE_CHECKING, Literal

from fastapi import HTTPException, status, Request, Response, exceptions as fastapi_exc
from fastapi.responses import JSONResponse
from loguru import logger
from psycopg import errors as psycopg_errors
from sqlalchemy import exc as sa_exc

from . import context, responses

if TYPE_CHECKING:
    from ..forms import HTMXForm

def error_response(
    request: Request,
    status_code: int,
    message: str,
    category: Literal["info", "success", "warning", "error"] = "error",
    redirect_endpoint: str | None = None,
    redirect_params: dict[str, str] | None = None,
) -> Response:
    """Build a request-safe JSON, HTML, or HTMX error response."""
    if request.url.path == "/api" or request.url.path.startswith("/api/"):
        return JSONResponse(content={"detail": message}, status_code=status_code)

    flash = responses.flash(message=message, category=category)

    with context.bind(request):
        if redirect_endpoint is not None:
            redirect = responses.url_for(redirect_endpoint)
            if redirect_params:
                redirect = redirect.include_query_params(**redirect_params)
            if request.headers.get("HX-Request") == "true":
                return responses.htmx_response(redirect=redirect, flash=flash)
            return responses.html_response(redirect=redirect, flash=flash)

        if request.headers.get("HX-Request") == "true":
            return responses.htmx_response(status=status_code, flash=flash)

        return responses.html_response(
            template="errors/page.html",
            active_page="",
            msg=message,
            code=status_code,
            status=status_code,
            flash=flash,
        )



class OpeNGSyncServerException(Exception):
    def __init__(self, message: str = "An unexpected error occurred. Please try again later."):
        super().__init__(message)
        self.message = message

    @staticmethod
    def Handler(request: Request, e: Exception) -> Response:
        logger.opt(exception=e).error(f"{request.method.upper()} {request.url.path}: {e}")
        if isinstance(e, OpeNGSyncServerException):
            message = e.message
        elif isinstance(e, HTTPException):
            message = e.detail
        else:
            message = "An unexpected error occurred. Please try again later."
        status_code = e.status_code if isinstance(e, HTTPException) else status.HTTP_500_INTERNAL_SERVER_ERROR
        return error_response(request, status_code, message)
    

class FormValidationException(HTTPException):
    def __init__(
        self,
        form: "HTMXForm",
        status_code: int = status.HTTP_202_ACCEPTED,
        flash_message: str | None = None,
    ):
        super().__init__(status_code=status_code)
        self.form = form
        self.flash_message = flash_message

    @staticmethod
    def Handler(request: Request, exc: "FormValidationException") -> Response:
        logger.debug(f"Form validation failed: {exc.form.errors}")
        request.state.rollback = True
        # Exception handlers can run outside the middleware task that owns
        # the request ContextVar.  Bind the explicit request while rendering
        # the form response so templates and form helpers remain safe.
        with context.bind(request) as temp_response:
            response = exc.form.invalid_response_handler(request, exc)

        for header, value in temp_response.raw_headers:
            if header == b"set-cookie":
                response.raw_headers.append((header, value))
        return response

class NotFoundException(HTTPException):
    def __init__(self, message: str = "Not found"):
        super().__init__(status_code=status.HTTP_404_NOT_FOUND, detail=message)

    @staticmethod
    def Handler(request: Request, e: "NotFoundException") -> Response:
        detail = getattr(e, "detail", str(e))
        return error_response(request, status.HTTP_404_NOT_FOUND, detail, category="warning")

class UserNotAuthenticatedException(HTTPException):
    def __init__(self, message: str = "User not authenticated"):
        super().__init__(status_code=status.HTTP_401_UNAUTHORIZED, detail=message)

    @staticmethod
    def Handler(request: Request, e: "UserNotAuthenticatedException") -> Response:
        from . import auth

        # Back to the page the user asked for once they have signed in.
        page = auth.request_page(request)
        response = error_response(
            request, status.HTTP_401_UNAUTHORIZED, e.detail,
            category="warning", redirect_endpoint="login_page",
            redirect_params={auth.REDIRECT_PARAM: page} if page and page != "/" else None,
        )
        response.delete_cookie(key="access_token", path="/", samesite="lax")
        response.delete_cookie(key="csrf_token", path="/", samesite="lax")
        return response

class UserAccountSuspendedException(HTTPException):
    def __init__(self, message: str = "Your account is suspended, please contact us."):
        super().__init__(status_code=status.HTTP_401_UNAUTHORIZED, detail=message)

    @staticmethod
    def Handler(request: Request, e: "UserAccountSuspendedException") -> Response:
        response = error_response(
            request, status.HTTP_401_UNAUTHORIZED, e.detail,
            category="warning", redirect_endpoint="login_page",
        )
        response.delete_cookie(key="access_token", path="/", samesite="lax")
        response.delete_cookie(key="csrf_token", path="/", samesite="lax")
        return response

class NoPermissionsException(HTTPException):
    def __init__(self, detail: str = "Permission denied"):
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    @staticmethod
    def Handler(request: Request, e: "NoPermissionsException") -> Response:
        return error_response(request, status.HTTP_403_FORBIDDEN, e.detail)

FIX_PERMISSIONS_HINT = "Please let the sequencing facility know, so that they can fix the file permissions."


class FileNotReadableException(HTTPException):
    """A file to download exists but the service may not read it (core/file_access.py). Answered before nginx is
    asked to serve it, which would only give nginx's bare 403."""
    def __init__(self, path: str | Path, name: str | None = None):
        self.path = Path(path)
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"'{name or self.path.name}' cannot be downloaded: its file permissions do not let the download service read it. {FIX_PERMISSIONS_HINT}",
        )

    @staticmethod
    def Handler(request: Request, e: "FileNotReadableException") -> Response:
        logger.warning(f"{request.method.upper()} {request.url.path}: '{e.path}' is not readable by the service account; its owner should give it group read (chmod g+r)")
        return error_response(request, status.HTTP_403_FORBIDDEN, e.detail)


class BadRequestException(HTTPException):
    def __init__(self, detail: str = "Bad request"):
        super().__init__(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)

    @staticmethod
    def Handler(request: Request, e: "BadRequestException") -> Response:
        return error_response(request, status.HTTP_400_BAD_REQUEST, e.detail)

class TooManyRequestsException(HTTPException):
    def __init__(self, detail: str = "Too many requests"):
        super().__init__(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=detail)

    @staticmethod
    def Handler(request: Request, e: "TooManyRequestsException") -> Response:
        return error_response(request, status.HTTP_429_TOO_MANY_REQUESTS, e.detail, category="warning")

class MethodNotAllowedException(HTTPException):
    def __init__(self, detail: str = "Method not allowed"):
        super().__init__(status_code=status.HTTP_405_METHOD_NOT_ALLOWED, detail=detail)

    @staticmethod
    def Handler(request: Request, e: "MethodNotAllowedException") -> Response:
        return error_response(request, status.HTTP_405_METHOD_NOT_ALLOWED, e.detail)


def data_error_handler(request: Request, e: sa_exc.DataError) -> Response:
    """An id or number too large for its column (e.g. ``?project_id=99999999999``) is a bad request like
    any other invalid parameter; other data errors are unexpected and stay 500."""
    if isinstance(e.orig, psycopg_errors.NumericValueOutOfRange):
        logger.debug(f"Numeric parameter out of range: {request.method.upper()} {request.url.path}")
        return error_response(request, status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid request.")
    if isinstance(e.orig, psycopg_errors.StringDataRightTruncation):
        # a form field without max_length: answer like a validation error instead of a 500
        logger.warning(f"Value too long for its column: {request.method.upper()} {request.url.path}: {e.orig}")
        return error_response(request, status.HTTP_422_UNPROCESSABLE_CONTENT, "A value is too long.")
    return OpeNGSyncServerException.Handler(request, e)


def request_validation_exception_handler(
    request: Request,
    exc: fastapi_exc.RequestValidationError,
) -> Response:
    logger.debug(f"Request validation failed: {exc.errors()}")
    message = "Invalid request."
    return error_response(request, status.HTTP_422_UNPROCESSABLE_CONTENT, message)