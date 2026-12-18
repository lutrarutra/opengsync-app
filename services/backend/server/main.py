import datetime as dt

from fastapi import FastAPI, APIRouter, HTTPException, Query, Depends, exceptions as fastapi_exc
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from pydantic import BaseModel
from sqlalchemy import exc as sa_exc
from loguru import logger

from opengsync_db import exceptions as db_exc, models

from .core import lifespan, config, middleware, dependencies, exceptions as exc, context, responses, timeline
from . import routes


app = FastAPI(lifespan=lifespan.lifespan)
app.exception_handler(Exception)(exc.OpeNGSyncServerException.Handler)
app.exception_handler(fastapi_exc.RequestValidationError)(exc.request_validation_exception_handler)
app.exception_handler(sa_exc.DataError)(exc.data_error_handler)
app.exception_handler(HTTPException)(exc.OpeNGSyncServerException.Handler)

app.exception_handler(exc.UserNotAuthenticatedException)(exc.UserNotAuthenticatedException.Handler)
app.exception_handler(exc.FormValidationException)(exc.FormValidationException.Handler)
app.exception_handler(exc.UserAccountSuspendedException)(exc.UserAccountSuspendedException.Handler)
app.exception_handler(exc.NoPermissionsException)(exc.NoPermissionsException.Handler)
app.exception_handler(exc.TooManyRequestsException)(exc.TooManyRequestsException.Handler)
app.exception_handler(exc.FileNotReadableException)(exc.FileNotReadableException.Handler)
app.exception_handler(db_exc.NotFoundException)(exc.NotFoundException.Handler)
app.exception_handler(exc.NotFoundException)(exc.NotFoundException.Handler)

app.add_middleware(BaseHTTPMiddleware, dispatch=middleware.timing_middleware)  # type: ignore
app.add_middleware(BaseHTTPMiddleware, dispatch=middleware.csrf_middleware)  # type: ignore
app.add_middleware(BaseHTTPMiddleware, dispatch=middleware.parse_form_data)  # type: ignore
app.add_middleware(BaseHTTPMiddleware, dispatch=middleware.state_initialization_middleware)  # type: ignore
app.add_middleware(middleware.DBSessionCleanupMiddleware)
app.add_middleware(context.ContextMiddleware)
app.add_middleware(middleware.XForwardedPrefixMiddleware)
# outermost, so every response gets the headers, including early rejections
app.add_middleware(BaseHTTPMiddleware, dispatch=middleware.security_headers_middleware)  # type: ignore

class ErrorResponse(BaseModel):
    detail: str

router = APIRouter(responses={404: {"model": ErrorResponse}, 500: {"model": ErrorResponse}, 422: {"model": ErrorResponse}, 409: {"model": ErrorResponse}})

if config.settings.ENVIRONMENT != "prod":
    @routes.api.router.get("/invalidate-cache")
    def invalidate_cache(
        cache_invalidate: list[str] = Depends(dependencies.invalidate_cache),
        key: str | None = Query(None, description="Optional query string to further specify the cache entry to invalidate")
    ):
        if key is None:
            logger.debug("Invalidating all cache")
            cache_invalidate.append("*")
        else:
            logger.debug(f"Invalidating cache with key: {key}")
            cache_invalidate.append(key)

        return {"message": "ok"}

routes.api.router.get("/health")(lambda: {"status": "ok"})

app.include_router(routes.api.router, dependencies=[Depends(dependencies.csrf_protect)])
app.include_router(routes.api.tokens.router, dependencies=[Depends(dependencies.csrf_protect)])
app.include_router(routes.pages.router, dependencies=[Depends(dependencies.csrf_protect)])
app.include_router(routes.htmx.router, dependencies=[Depends(dependencies.csrf_protect)])

@app.get("/")
def dashboard(
    current_user: models.User = Depends(dependencies.require_user)
):
    if current_user.is_insider:
        # the timeline panels (hidden until added from a group's ⋯ menu): one per timeline view, its relevant events only
        relevant = {view: [kind for kind, t in timeline.EVENT_TYPES.items() if view in t.relevant] for view in timeline.VIEWS}
        return responses.html_response(
            template="dashboard-insider.html", today=dt.date.today(), timeline_views=timeline.VIEWS, timeline_relevant=relevant,
        )
    return responses.html_response(template="dashboard-user.html")
    

@app.get("/help", dependencies=[Depends(dependencies.get_user)])
def help():
    # Resolve the (optional) user so the template sees current_user; the page stays public
    return responses.html_response(template="help.html")

@app.get("/status")
def status():
    return PlainTextResponse("OK")

if config.settings.ENVIRONMENT != "production":
    @app.get("/test")
    def test_route():
        return {"message": "This is a test route."}



# Static assets are required in every environment. Production images copy the
# JavaScript/images/resources into /static, while development mounts them from
# the application source tree.
app.mount("/static", StaticFiles(directory="/static"), name="static")