from fastapi import APIRouter, Depends

from opengsync_db import SyncSession, models, queries as Q

from ...core import dependencies, responses

router = APIRouter(prefix="/organisms", tags=["organisms"])


@router.get("/")
def organisms_page():
    return responses.html_response(template="organisms_page.html", title="Organisms")


@router.get("/{organism_id}")
def organism_page(
    organism_id: int,
    session: SyncSession = Depends(dependencies.db_session),
):
    organism = session.get_one(Q.organism.select(id=organism_id))
    return responses.html_response(
        template="organism_page.html",
        organism=organism,
        num_samples=session.count(Q.sample.select().where(models.Sample.organism_id == organism.id)),
        # the name and scientific name are always aliases
        fixed_alias_keys={Q.organism.normalize(organism.name), Q.organism.normalize(organism.scientific_name or "")},
        title=f"Organism {organism.name}",
    )
