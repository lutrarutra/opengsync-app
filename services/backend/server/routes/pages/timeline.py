import datetime as dt
from typing import cast

from fastapi import APIRouter, Depends, Query

from opengsync_db import SyncSession, models

from ...core import dependencies, responses, exceptions as exc, timeline as tl
from ...core.search import SEARCH_KINDS, search_groups

router = APIRouter(prefix="/timeline", tags=["timeline"])

MAX_DAYS = 366


MAX_SHOW = 200

# the navbar search's kinds (core/search.py) that the timeline can show, and what each is called there (tl.SHOW_KINDS)
SEARCHABLE: dict[str, tl.ShowKind] = {"seq_request": "request", "project": "project", "experiment": "experiment", "lab_prep": "prep", "pool": "pool"}
assert set(SEARCHABLE) <= set(SEARCH_KINDS) and set(SEARCHABLE.values()) == set(tl.SHOW_KINDS)
SEARCH_PER_KIND = 6
SEARCH_SINGLE_KIND = 30


@router.get("/")
def timeline_page(
    show: str | None = Query(None, description="Records to show on their own (see timeline_show), e.g. project:12,pool:3"),
    view: str | None = Query(None, description="The view to open on (the dashboard's timeline panels link here)"),
):
    """A calendar of events from what the database records, in one of its views (pools, samples, preps, projects).
    It loads each view from timeline_data when picked, and more weeks as it scrolls. With show, only those records
    (from timeline_show), zoomed to fit their events.
    The page keeps its address in step with what it shows (static/js/timeline.js reads and writes these, the server
    only view): view, events (relevant or all), and the time window as days (that many, today at its usual place) or
    start and end (ISO dates, both included), e.g. ?view=projects&events=all&start=2026-09-01&end=2026-12-31."""
    return responses.html_response(
        template="timeline_page.html", title="Timeline", today=dt.date.today(), event_types=tl.EVENT_TYPES, views=tl.VIEWS,
        show=show or None, view=view if view in tl.VIEWS else None, search_kinds=[SEARCH_KINDS[key] for key in SEARCH_KINDS if key in SEARCHABLE],
        # for the search's picked list: a ref's kind ("pool") -> its search kind and label
        show_kinds={show_kind: {"key": key, "label": SEARCH_KINDS[key].label} for key, show_kind in SEARCHABLE.items()},
    )


def parse_refs(refs: str) -> list[tuple[tl.ShowKind, int]]:
    """"project:12,pool:3" -> [("project", 12), ("pool", 3)]."""
    parsed: list[tuple[tl.ShowKind, int]] = []
    for ref in filter(None, (r.strip() for r in refs.split(","))):
        kind, _, id = ref.partition(":")
        if kind not in tl.SHOW_KINDS or not id.isdigit():
            raise exc.BadRequestException(f"Not something the timeline can show: {ref!r} (use one of {', '.join(tl.SHOW_KINDS)} and an id, e.g. project:12)")
        parsed.append((cast(tl.ShowKind, kind), int(id)))
    if not parsed or len(parsed) > MAX_SHOW:
        raise exc.BadRequestException(f"Ask for 1 to {MAX_SHOW} records")
    return parsed


@router.get("/show")
def timeline_show(
    session: SyncSession = Depends(dependencies.db_session), refs: str = Query(..., description="e.g. project:12,pool:3"),
    current_user: models.User = Depends(dependencies.require_insider),
) -> dict:
    """These records only, one row each with all their events (also closed and old ones), and the days they span."""
    return tl.show(session, parse_refs(refs), user_id=current_user.id)


@router.get("/data")
def timeline_data(
    session: SyncSession = Depends(dependencies.db_session), start: dt.date = Query(...), end: dt.date = Query(...),
    view: tl.View = Query("pools"), current_user: models.User = Depends(dependencies.require_insider),
) -> dict:
    """One view's groups with events between start and end (inclusive), for the calendar's lazy loading."""
    if end < start or (end - start).days > MAX_DAYS:
        raise exc.BadRequestException(f"Pick a range of at most {MAX_DAYS} days")
    return tl.load(session, start, end, view, user_id=current_user.id)


@router.get("/search")
def timeline_search(
    session: SyncSession = Depends(dependencies.db_session), q: str = Query("", max_length=256), kind: str = Query("all"),
):
    """The search over the timeline (its search button): matches among what it can show, ranked like the navbar
    search, as rows to pick from (their "ref", e.g. pool:3, goes to timeline_page's show)."""
    if kind != "all" and kind not in SEARCHABLE:
        raise exc.BadRequestException()
    kinds = [key for key in SEARCH_KINDS if key in SEARCHABLE] if kind == "all" else [kind]
    groups = search_groups(session, q, kinds, SEARCH_PER_KIND if kind == "all" else SEARCH_SINGLE_KIND)
    if groups is None:
        return responses.html_response()
    return responses.html_response(template="components/timeline-search-results.html", groups=groups, q=q.strip(), kind=kind, refs=SEARCHABLE)
