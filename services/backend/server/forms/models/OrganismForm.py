from typing import Literal

from fastapi import Depends, Response

from opengsync_db import queries as Q, SyncSession, models, actions, exceptions as db_exc

from ...core import responses, dependencies, exceptions as exc
from ...components import inputs
from ..HTMXForm import HTMXForm, RouteFunc, FormFunc, htmx_route


class OrganismForm(HTMXForm):
    """Create or edit an organism (insiders). Only the name is required: mixed organisms (e.g. 'Human-Mouse') and
    organisms NCBI has no entry for have no scientific name or tax id."""
    template_path = "forms/organism.html"

    name = inputs.string.StringInputField(
        "Name", max_length=models.Organism.MAX_NAME_LENGTH, min_length=2,
        description="Shown everywhere, e.g. 'Human' or 'Human-Mouse'.",
    )
    scientific_name = inputs.string.StringInputField(
        "Scientific Name", max_length=models.Organism.MAX_NAME_LENGTH, required=False,
        description="E.g. 'Homo sapiens'. Leave empty for mixed organisms.",
    )
    tax_id = inputs.numeric.IntInputField(
        "NCBI Tax ID", required=False, ge=1, description="Optional NCBI taxonomy id, e.g. 9606.",
    )
    verified = inputs.boolean.BooleanInputField(
        "Verified", description="Checked by staff. Unverified organisms were created from submissions.",
    )

    def __init__(self, form_type: Literal["create", "edit"], organism: models.Organism | None) -> None:
        super().__init__()
        self.form_type = form_type
        self.organism = organism
        if organism is None and form_type == "edit":
            raise ValueError("Organism must be provided for edit form.")
        elif organism is not None and form_type == "create":
            raise ValueError("Organism must not be provided for create form.")

    @classmethod
    def Init(cls, form_type: Literal["create", "edit"]) -> FormFunc:
        def dependency(
            organism_id: int | None = None,
            session: SyncSession = Depends(dependencies.db_session),
            _: models.User = Depends(dependencies.require_insider),
        ) -> "OrganismForm":
            if form_type == "edit" and organism_id is None:
                raise exc.BadRequestException("Organism ID must be provided for edit form.")
            organism = session.get_one(Q.organism.select(id=organism_id)) if organism_id is not None else None
            return OrganismForm(form_type=form_type, organism=organism)
        return dependency

    def _check_unique(self, session: SyncSession) -> None:
        """The name, scientific name and tax id are unique, and the names must not be another organism's aliases."""
        own_id = self.organism.id if self.organism is not None else None

        def other(stmt) -> models.Organism | None:
            if own_id is not None:
                stmt = stmt.where(models.Organism.id != own_id)
            return session.first(stmt)

        name = self.name.data.strip()
        if (found := other(Q.organism.select(name=name))) is not None:
            self.name.errors.append(f"'{found.name}' already exists.")
        if self.scientific_name.data and (found := other(
            Q.organism.select().where(models.Organism.scientific_name == self.scientific_name.data.strip())
        )) is not None:
            self.scientific_name.errors.append(f"'{found.name}' already has this scientific name.")
        if self.tax_id.data is not None and (found := other(Q.organism.select(tax_id=self.tax_id.data))) is not None:
            self.tax_id.errors.append(f"'{found.name}' already has this tax id.")

        for field in (self.name, self.scientific_name):
            if not field.data or field.errors:
                continue
            if not (key := Q.organism.normalize(field.data)):
                field.errors.append("Must contain letters or digits.")
            elif (alias := session.get(models.OrganismAlias, key)) is not None and alias.organism_id != own_id:
                field.errors.append(f"'{field.data.strip()}' is an alias of '{alias.organism.name}': merge into it instead.")

        if self.name.errors or self.scientific_name.errors or self.tax_id.errors:
            raise exc.FormValidationException(self)

    @htmx_route("GET", "/{organism_id}/edit", name="Edit")
    def RenderEdit(cls) -> RouteFunc:
        def route(form: "OrganismForm" = Depends(OrganismForm.Init(form_type="edit"))):
            assert form.organism is not None
            form.name.data = form.organism.name
            form.scientific_name.data = form.organism.scientific_name
            form.tax_id.data = form.organism.tax_id
            form.verified.data = form.organism.verified
            return form.make_response()
        return route

    @htmx_route("GET", "/create", name="Create")
    def RenderCreate(cls) -> RouteFunc:
        def route(form: "OrganismForm" = Depends(OrganismForm.Init(form_type="create"))):
            form.verified.data = True
            return form.make_response()
        return route

    @htmx_route("POST", "/{organism_id}/edit", name="Edit")
    def Edit(cls) -> RouteFunc:
        def submit(
            session: SyncSession = Depends(dependencies.db_session),
            form: "OrganismForm" = Depends(OrganismForm.Validate(form_type="edit")),
        ) -> Response:
            assert form.organism is not None
            form._check_unique(session)
            organism = form.organism
            organism.name = form.name.data.strip()
            organism.scientific_name = form.scientific_name.data.strip() if form.scientific_name.data else None
            organism.tax_id = form.tax_id.data
            organism.verified = form.verified.data
            session.save(organism, flush=True)
            try:
                actions.sync_organism_name_aliases(session, organism)
            except db_exc.NotUniqueValue as e:
                raise exc.BadRequestException(str(e))
            return responses.htmx_response(
                redirect=responses.url_for("organism_page", organism_id=organism.id),
                flash=responses.flash("Organism updated!", "success"),
            )
        return submit

    @htmx_route("POST", "/create", name="Create")
    def Create(cls) -> RouteFunc:
        def submit(
            session: SyncSession = Depends(dependencies.db_session),
            form: "OrganismForm" = Depends(OrganismForm.Validate(form_type="create")),
        ) -> Response:
            form._check_unique(session)
            organism = session.save(Q.organism.create(
                name=form.name.data,
                scientific_name=form.scientific_name.data,
                tax_id=form.tax_id.data,
                verified=form.verified.data,
            ), flush=True)
            return responses.htmx_response(
                redirect=responses.url_for("organism_page", organism_id=organism.id),
                flash=responses.flash("Organism created!", "success"),
            )
        return submit
