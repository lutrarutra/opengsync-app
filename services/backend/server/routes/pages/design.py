from fastapi import APIRouter

from ...core import responses

router = APIRouter(prefix="/design", tags=["design"])


@router.get("/")
def design():
    """The planning board (loaded by htmx): which pools go on which flow cell."""
    return responses.html_response(template="design_page.html", title="Design")
