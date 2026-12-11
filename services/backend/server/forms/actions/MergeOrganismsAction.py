from fastapi import Depends, Response

from opengsync_db import SyncSession, models, queries as Q, actions

from ...core import responses, dependencies, exceptions as exc
from ...components import inputs
from ..HTMXForm import HTMXForm, RouteFunc, FormFunc, htmx_route


class MergeOrganismsAction(HTMXForm):
    """Fold an organism into another (insiders): its samples and aliases, its name included, move to the target,
    so the same text resolves to the target from now on. Typical for unverified organisms created from submissions."""
    template_path = "actions/merge-organisms.html"

    target = inputs.searchable.SearchableInputField("Merge Into", route="search_organisms", placeholder="Search organisms…")

    def __init__(self, organism: models.Organism, num_samples: int) -> None:
        super().__init__()
        self.organism = organism
        self.num_samples = num_samples
        self.post_url = responses.url_for("MergeOrganismsAction.Submit", organism_id=organism.id)

    @classmethod
    def Init(cls) -> FormFunc:
        def dependency(
            organism_id: int,
            session: SyncSession = Depends(dependencies.db_session),
            _: models.User = Depends(dependencies.require_insider),
        ) -> "MergeOrganismsAction":
            organism = session.get_one(Q.organism.select(id=organism_id))
            num_samples = session.count(Q.sample.select().where(models.Sample.organism_id == organism.id))
            return MergeOrganismsAction(organism=organism, num_samples=num_samples)
        return dependency

    @htmx_route("GET", "/{organism_id}/merge", name="Submit")
    def Render(cls) -> RouteFunc:
        def route(form: "MergeOrganismsAction" = Depends(MergeOrganismsAction.Init())):
            return form.make_response()
        return route

    @htmx_route("POST", "/{organism_id}/merge", name="Submit")
    def Submit(cls) -> RouteFunc:
        def submit(
            session: SyncSession = Depends(dependencies.db_session),
            form: "MergeOrganismsAction" = Depends(MergeOrganismsAction.Validate()),
        ) -> Response:
            if form.target.data == form.organism.id:
                form.target.errors.append("Select another organism.")
                raise exc.FormValidationException(form)
            if (target := session.first(Q.organism.select(id=form.target.data))) is None:
                form.target.errors.append("Invalid organism selected.")
                raise exc.FormValidationException(form)

            name = form.organism.name
            actions.merge_organisms(session, organism_dst=target, organism_src=form.organism)
            return responses.htmx_response(
                redirect=responses.url_for("organism_page", organism_id=target.id),
                flash=responses.flash(
                    f"Merged '{name}' into '{target.name}' ({form.num_samples} sample{'s' if form.num_samples != 1 else ''}).",
                    "success",
                ),
            )
        return submit
