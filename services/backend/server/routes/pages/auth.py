from fastapi import APIRouter, Depends, Query, Request

from ...core import auth, dependencies, responses

router = APIRouter(
    prefix="/auth",
    tags=["auth"],
    dependencies=[Depends(dependencies.rate_limit("20/minute"))],
)


@router.get("/reset-password/{token}")
def reset_password_page(token: str):
    return responses.html_response(template="reset_password_page.html", token=token)

@router.get("/activate/{token}")
def activation_page(token: str):
    return responses.html_response(template="activation_page.html", token=token)

@router.get("/login")
def login_page(
    request: Request,
    redirect: str | None = Query(default=None, alias=auth.REDIRECT_PARAM),
    current_user_id: int | None = Depends(dependencies.get_user_id)
):
    """``?redirect=/some/page`` is where to go after signing in (an app path; anything else is ignored)."""
    if current_user_id is not None:
        return responses.html_response(redirect=auth.redirect_url(request, redirect))

    return responses.html_response(template="auth_page.html", login_redirect=auth.safe_redirect(redirect))

@router.get("/complete-registration/{token}")
def complete_registration_page(token: str):
    return responses.html_response(template="complete_registration_page.html", token=token)