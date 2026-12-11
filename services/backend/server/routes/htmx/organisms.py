from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import orm

from opengsync_db import models, SyncSession, queries as Q, actions, exceptions as db_exc

from ...core import dependencies, responses, query_options, runtime, exceptions as exc
from ... import forms
from ...components.tables import Table, TableState, Col, Text, Exact, Variant

router = APIRouter(prefix="/organisms", tags=["organisms"])

O = models.Organism


class OrganismTable(Table):
    key = "org"
    model = models.Organism
    noun = "organisms"
    default_sort = ("name", "asc")
    load = (
        orm.selectinload(O.aliases),
        orm.with_expression(O._num_samples, Q.organism.num_samples()),
    )
    columns = [
        Col("id", "ID", sort=True, search=Exact(O.id), hideable=False, size=1),
        Col("name", "Name", sort=True, search=Text(O.name, compact=True), hideable=False, size=4),
        Col("scientific_name", "Scientific Name", sort=True, search=Text(O.scientific_name), size=4),
        Col("tax_id", "Tax ID", sort=True, search=Exact(O.tax_id), size=2),
        Col("verified", "Verified", sort=True, size=1.5),
        Col("num_samples", "# Samples", sort=Q.organism.num_samples(), size=1.5),
        Col("aliases", "Aliases", search=Text(models.OrganismAlias.alias, via=O.aliases), size=6),
    ]
    variants = {
        "default": Variant(
            ["id", "name", "scientific_name", "tax_id", "verified", "num_samples", "aliases"],
            "components/tables/rows/organism.html", dom_id="organism-table",
        ),
    }


@router.get("/render-table-page", dependencies=[Depends(dependencies.require_insider)])
def render_organism_table(
    state: TableState = Depends(OrganismTable.params),
    current_user: models.User = Depends(dependencies.require_user),
    session: SyncSession = Depends(dependencies.db_session),
) -> Response:
    table = OrganismTable(state, route="render_organism_table", user=current_user)
    return table.render(session, Q.organism.select())


@router.get("/query")
def query_organisms(
    word: str | None = Query(None, description="Search word for organism name or alias"),
    page: int = Query(0, ge=0, description="Page number, starting from 0"),
    session: SyncSession = Depends(dependencies.db_session),
) -> Response:
    """Options for a spreadsheet QueryColumn. Organisms are visible to every user."""
    organisms, count = session.page(Q.organism.search(word=word), page=page, limit=query_options.QUERY_PAGE_SIZE)
    return responses.query_options_response(
        ((organism.id, organism.name) for organism in organisms),
        has_more=(page + 1) * query_options.QUERY_PAGE_SIZE < count,
    )


@router.get("/search")
def search_organisms(
    word: str | None = Query(None, description="Search word for organism name or alias"),
    selected_id: int | None = Query(None, description="Currently selected organism"),
    page: int = Query(0, ge=0, description="Page number, starting from 0"),
    session: SyncSession = Depends(dependencies.db_session),
) -> Response:
    """Options for a SearchableInputField."""
    if selected_id is not None and not word:
        stmt = Q.organism.select(id=selected_id)
    else:
        stmt = Q.organism.search(word=word)
    return query_options.search_response(session, stmt, page=page, option=query_options.organism_option)


@router.post("/{organism_id}/aliases", dependencies=[Depends(dependencies.require_insider)])
def add_organism_alias(
    request: runtime.Request,
    organism_id: int,
    session: SyncSession = Depends(dependencies.db_session),
) -> Response:
    organism = session.get_one(Q.organism.select(id=organism_id))
    alias = str((request.state.form_data or {}).get("alias") or "")
    if len(alias.strip()) > models.Organism.MAX_NAME_LENGTH:
        return responses.htmx_response(flash=responses.flash(f"An alias can have at most {models.Organism.MAX_NAME_LENGTH} characters.", "warning"))
    try:
        added = actions.add_organism_alias(session, organism, alias)
    except (db_exc.InvalidValue, db_exc.NotUniqueValue) as e:
        return responses.htmx_response(flash=responses.flash(str(e), "warning"))
    return responses.htmx_response(
        redirect=responses.url_for("organism_page", organism_id=organism.id),
        flash=responses.flash(f"Alias '{alias.strip()}' added." if added else f"'{alias.strip()}' is already an alias.", "success"),
    )


@router.delete("/{organism_id}/aliases", dependencies=[Depends(dependencies.require_insider)])
def remove_organism_alias(
    organism_id: int,
    key: str = Query(..., description="Normalized alias to remove"),
    session: SyncSession = Depends(dependencies.db_session),
) -> Response:
    organism = session.get_one(Q.organism.select(id=organism_id))
    try:
        actions.remove_organism_alias(session, organism, key)
    except (db_exc.InvalidOperation, db_exc.NotFoundException) as e:
        return responses.htmx_response(flash=responses.flash(str(e), "warning"))
    return responses.htmx_response(
        redirect=responses.url_for("organism_page", organism_id=organism.id),
        flash=responses.flash("Alias removed.", "success"),
    )


@router.delete("/{organism_id}/delete", dependencies=[Depends(dependencies.require_insider)])
def delete_organism(
    organism_id: int,
    session: SyncSession = Depends(dependencies.db_session),
) -> Response:
    """Only organisms without samples can be deleted; the others are merged into another organism."""
    organism = session.get_one(Q.organism.select(id=organism_id))
    if session.exists(Q.sample.select().where(models.Sample.organism_id == organism.id)):
        raise exc.BadRequestException(f"'{organism.name}' still has samples: merge it into another organism instead.")
    session.delete(organism)
    return responses.htmx_response(
        redirect=responses.url_for("organisms_page"),
        flash=responses.flash(f"Organism '{organism.name}' deleted.", "success"),
    )


router.include_router(forms.models.OrganismForm.Router())
router.include_router(forms.actions.MergeOrganismsAction.Router())
