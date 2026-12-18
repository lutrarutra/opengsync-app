from fastapi import Depends, Response

from opengsync_db import queries as Q, SyncSession, models, categories as C
from opengsync_db.transitions import run_operation, create as create_ops, manual as manual_ops

from ...core import responses, dependencies, exceptions as exc
from ...components import inputs
from ..HTMXForm import HTMXForm, RouteFunc, FormFunc, htmx_route
from ..common import sample_edit, library_edit


def _check_sample_name(val: str) -> str | None:
    """Validate sample name: only letters, digits, underscores, and dots allowed."""
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.")
    for c in val:
        if c not in allowed:
            return f"Invalid character in name: '{c}'. You can only use letters, digits and the following special characters: ['_', '.']"
    return None


class SampleForm(HTMXForm):
    template_path = "forms/sample.html"
    status_comment = inputs.string.StringInputField(
        "Reason for status change (optional)", required=False, max_length=512, hidden=True,
        placeholder="Stored in the status history",
    )

    name = inputs.string.StringInputField(
        "Sample Name", max_length=models.Sample.name.type.length, min_length=3,
    )
    status = inputs.selectable.SelectableInputField(
        "Status", required=False, options=C.SampleStatus.as_selectable(),
    )
    organism = inputs.searchable.SearchableInputField(
        "Organism", route="search_organisms", placeholder="Search organisms…",
    )

    def __init__(self, sample: models.Sample) -> None:
        super().__init__()
        self.sample = sample
        self.access_level = C.AccessLevel.NONE
        # Name and organism: admin-only once the sample has a sequenced library (Q.sample.edit_access_level)
        self.locked = False
        self.post_url = responses.url_for("SampleForm.Edit", sample_id=sample.id)

    @classmethod
    def Init(cls) -> FormFunc:
        def dependency(
            sample_id: int,
            session: SyncSession = Depends(dependencies.db_session),
            access_level: C.AccessLevel = Depends(dependencies.sample_permissions),
            user_id: int = Depends(dependencies.require_user_id),
        ) -> "SampleForm":
            if access_level < C.AccessLevel.WRITE:
                raise exc.NoPermissionsException("You do not have permission to edit this sample.")
            sample = session.get_one(Q.sample.select(id=sample_id))
            form = SampleForm(sample=sample)
            form.access_level = access_level
            form.status.read_only = access_level < C.AccessLevel.INSIDER
            form.locked = session.get_access_level(Q.sample.edit_permissions(sample_id, user_id)) < C.AccessLevel.WRITE
            if form.locked:
                form.name.read_only = True
                form.organism.read_only = True
                form.name.description = sample_edit.SAMPLE_LOCKED
            return form

        return dependency

    @htmx_route("GET", "/{sample_id}/edit", name="Edit")
    def RenderEdit(cls) -> RouteFunc:
        def route(
            form: "SampleForm" = Depends(SampleForm.Init())
        ):
            form.name.data = form.sample.name
            form.organism.data = form.sample.organism_id
            form.organism.text = form.sample.organism.name
            form.status.data = form.sample.status.id if form.sample.status is not None else None
            form.status_comment.hidden = bool(form.status.read_only)
            return form.make_response()
        return route

    @htmx_route("POST", "/{sample_id}/edit", name="Edit")
    def Edit(cls) -> RouteFunc:
        def submit(
            session: SyncSession = Depends(dependencies.db_session),
            current_user_id: int = Depends(dependencies.require_user_id),
            form: "SampleForm" = Depends(SampleForm.Validate()),
    ) -> Response:
            if form.locked and (form.name.data != form.sample.name or form.organism.data != form.sample.organism_id):
                form.name.errors.append(sample_edit.SAMPLE_LOCKED)
                raise exc.FormValidationException(form)

            # Validate name characters
            if error := _check_sample_name(form.name.data):
                form.name.errors.append(error)
                raise exc.FormValidationException(form)

            current_status_id = form.sample.status.id if form.sample.status is not None else None
            if form.access_level < C.AccessLevel.INSIDER and form.status.data != current_status_id:
                form.status.errors.append("Only insiders can change sample status.")
                raise exc.FormValidationException(form)

            for user_sample in form.sample.project.samples:
                if form.name.data == user_sample.name and form.sample.id != user_sample.id:
                    form.name.errors.append("Project already has a sample with this name.")
                    raise exc.FormValidationException(form)

            if (organism := session.first(Q.organism.select(id=form.organism.data))) is None:
                form.organism.errors.append("Invalid organism selected.")
                raise exc.FormValidationException(form)

            # Renaming the sample renames the libraries named after it, so those must be editable too
            if form.name.data != form.sample.name:
                renamed = [library.id for library in sample_edit.libraries_named_after(session, form.sample)]
                if locked := library_edit.not_editable(session, current_user_id, renamed):
                    form.name.errors.append(f"Renaming changes the name of these libraries, which you can no longer edit: {', '.join(locked)}")
                    raise exc.FormValidationException(form)

            with run_operation(session, manual_ops.EDIT_SAMPLE, subject=form.sample, comment=form.status_comment.data):
                sample_edit.rename(session, form.sample, form.name.data)
                form.sample.organism = organism
                form.sample.status = C.SampleStatus.get(form.status.data) if form.status.data is not None else None
                session.save(form.sample)

            return responses.htmx_response(
                redirect=responses.url_for("sample_page", sample_id=form.sample.id),
                flash=responses.flash("Changes saved!", "success"),
            )
        return submit