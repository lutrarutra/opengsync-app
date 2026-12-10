"""Kinds shown by the navbar search: how each one is labelled, drawn and linked.

Matching lives in opengsync_db.queries.search; adding a kind means a branch there and an entry here.
The CSS class `gs-kind-<key>` (static/style/global-search.css) gives each kind its colour.
"""
from dataclasses import dataclass, field
from typing import Any

from markupsafe import Markup, escape

from opengsync_db import queries as Q


@dataclass(frozen=True)
class SearchKind:
    key: str
    label: str
    plural: str
    icon: str
    endpoint: str
    id_param: str


SEARCH_KINDS: dict[str, SearchKind] = {kind.key: kind for kind in (
    SearchKind("seq_request", "Request", "Requests", "bi-inbox", "seq_request_page", "seq_request_id"),
    SearchKind("project", "Project", "Projects", "bi-folder", "project_page", "project_id"),
    SearchKind("experiment", "Experiment", "Experiments", "bi-hdd-rack", "experiment_page", "experiment_id"),
    SearchKind("lab_prep", "Prep", "Preps", "bi-eyedropper", "lab_prep_page", "lab_prep_id"),
    SearchKind("pool", "Pool", "Pools", "bi-droplet", "pool_page", "pool_id"),
    SearchKind("sample", "Sample", "Samples", "bi-prescription2", "sample_page", "sample_id"),
    SearchKind("library", "Library", "Libraries", "bi-flask", "library_page", "library_id"),
    SearchKind("user", "User", "Users", "bi-person", "user_page", "user_id"),
    SearchKind("group", "Group", "Groups", "bi-people", "group_page", "group_id"),
    SearchKind("index_kit", "Index kit", "Index kits", "bi-upc", "index_kit_page", "index_kit_id"),
    SearchKind("library_kit", "Library kit", "Library kits", "bi-box-seam", "kit_page", "kit_id"),
    SearchKind("feature_kit", "Feature kit", "Feature kits", "bi-tags", "feature_kit_page", "feature_kit_id"),
    SearchKind("protocol", "Protocol", "Protocols", "bi-journal-text", "protocol_page", "protocol_id"),
)}

assert tuple(SEARCH_KINDS) == Q.search.KINDS, "SEARCH_KINDS must list the kinds of queries.search in order"


@dataclass
class SearchHit:
    id: int
    url: str
    code: Markup | None
    label: Markup
    detail: Markup | None


@dataclass
class SearchGroup:
    kind: SearchKind
    total: int
    best_score: float
    hits: list[SearchHit] = field(default_factory=list)


def _highlight(text: str | None, needle: str) -> Markup | None:
    """Escape `text`, wrapping the first case-insensitive occurrence of `needle` in <mark>."""
    if text is None:
        return None
    lowered = text.lower()
    # lower() can change the length of some characters, which would misalign the slices
    if len(lowered) != len(text) or (start := lowered.find(needle)) < 0:
        return escape(text)
    end = start + len(needle)
    return Markup("{}<mark>{}</mark>{}").format(text[:start], text[start:end], text[end:])


def search_groups(session: Any, q: str, kinds: list[str], limit_per_kind: int) -> list[SearchGroup] | None:
    """The hits for q among kinds, grouped by kind, most relevant kind first (None: q too short to search). Shared
    by the navbar search and the timeline's search."""
    from . import responses   # here: templates imports this module, and responses imports templates

    if (query := Q.search.SearchQuery.parse(q)) is None:
        return None
    session.execute(Q.search.threshold_statement())
    rows = session.execute(Q.search.search(query, kinds, limit_per_kind=limit_per_kind)).all()

    groups: dict[str, SearchGroup] = {}
    # UNION ALL does not guarantee that each branch keeps its ORDER BY
    for row in sorted(rows, key=lambda r: (-r.score, -r.id)):
        search_kind = SEARCH_KINDS[row.kind]
        if (group := groups.get(row.kind)) is None:
            group = groups[row.kind] = SearchGroup(kind=search_kind, total=row.total, best_score=row.score)
        group.hits.append(SearchHit(
            id=row.id,
            url=str(responses.url_for(search_kind.endpoint, **{search_kind.id_param: row.id})),
            code=_highlight(row.code, query.text),
            label=_highlight(row.label, query.text) or escape(""),
            # details can match too (owner name, library sample name)
            detail=_highlight(row.detail, query.text),
        ))

    # most relevant kind first, so "BSR_0012" puts requests on top; ties keep the registry order
    order = list(SEARCH_KINDS)
    return sorted(groups.values(), key=lambda g: (-g.best_score, order.index(g.kind.key)))
