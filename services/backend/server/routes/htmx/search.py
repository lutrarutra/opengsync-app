from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from opengsync_db import SyncSession

from ...core import dependencies, responses, exceptions as exc
from ...core.search import SEARCH_KINDS, search_groups

router = APIRouter(prefix="/search", tags=["search"])

PER_KIND_LIMIT = 5
SINGLE_KIND_LIMIT = 20


@router.get("")
def global_search(
    q: str = Query("", max_length=256),
    kind: str = Query("all"),
    session: SyncSession = Depends(dependencies.db_session),
) -> Response:
    if kind != "all" and kind not in SEARCH_KINDS:
        raise exc.BadRequestException()

    kinds = list(SEARCH_KINDS) if kind == "all" else [kind]
    ranked = search_groups(session, q, kinds, PER_KIND_LIMIT if kind == "all" else SINGLE_KIND_LIMIT)
    if ranked is None:
        return responses.html_response()

    return responses.html_response(
        template="components/global-search-results.html",
        groups=ranked, q=q.strip(), kind=kind,
    )
