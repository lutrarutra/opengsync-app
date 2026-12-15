import json

from fastapi import Depends, Response

from opengsync_db import SyncSession, queries as Q, categories as C, actions
from opengsync_db.categories import LibraryStatus, LibraryType, LabChecklistType

from ...core import dependencies, exceptions as exc, responses
from ...components import inputs
from ..HTMXForm import RouteFunc, htmx_route, HTMXForm, FormFunc


class LibraryPrepAction(HTMXForm):
    template_path = "actions/library-prep.html"

    selected_library_ids = inputs.tables.LibrarySelectTableField(
        "Libraries",
        "library-prep",
        status_in=[LibraryStatus.ACCEPTED],
        in_lab_prep=False,  # a stale PREPARING library without a prep still shows when the status filter allows it
        select_all=True,
        required=True,
    )

    def __init__(
        self,
        lab_prep_id: int,
        library_type_filter: list[C.LibraryType] | None = None,
        is_qc: bool = False,
    ) -> None:
        super().__init__()
        self.lab_prep_id = lab_prep_id
        self.library_type_filter = library_type_filter
        self.is_qc = is_qc
        params = self.selected_library_ids.query_params
        # QC preps take only libraries of QC-only requests, other preps never do.
        params["qc_only"] = json.dumps(is_qc)
        if is_qc:
            # Received libraries by default; the status filter can be widened to accepted or draft ones.
            params["status_in"] = json.dumps([LibraryStatus.STORED.id])

    @classmethod
    def Init(cls) -> "FormFunc":
        def dependency(
            lab_prep_id: int,
            session: SyncSession = Depends(dependencies.db_session),
            _ = Depends(dependencies.require_insider),
        ) -> "LibraryPrepAction":
            lab_prep = session.get_one(Q.lab_prep.select(id=lab_prep_id))

            library_type_filter: list[C.LibraryType] | None = None
            if lab_prep.checklist_type == LabChecklistType.CUSTOM:
                library_type_filter = None
            else:
                library_type_filter = LibraryType.get_check_list_library_types(lab_prep.checklist_type) or None

            return cls(lab_prep_id=lab_prep_id, library_type_filter=library_type_filter, is_qc=lab_prep.is_qc)
        return dependency

    @htmx_route("GET", "/library-prep/{lab_prep_id}", name="Begin")
    def Begin(cls) -> RouteFunc:
        def route(
            form: "LibraryPrepAction" = Depends(LibraryPrepAction.Init()),
        ) -> Response:
            if form.library_type_filter is not None:
                form.selected_library_ids.query_params["type_in"] = json.dumps(
                    [t.id for t in form.library_type_filter]
                )
            return form.make_response()
        return route

    @htmx_route("POST", "/library-prep/{lab_prep_id}", name="Submit")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "LibraryPrepAction" = Depends(LibraryPrepAction.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            lab_prep = session.get_one(Q.lab_prep.select(id=form.lab_prep_id))
            if lab_prep is None:
                raise exc.NotFoundException()

            libraries = form.selected_library_ids.get_selected_libraries(session=session)
            for library in libraries:
                if (error := actions.qc_prep_library_error(lab_prep, library)) is not None:
                    form.add_general_error(error)
            if form.errors:
                raise exc.FormValidationException(form)
            actions.add_libraries_to_prep(session, lab_prep=lab_prep, libraries=libraries)

            return responses.htmx_response(
                redirect=responses.url_for("lab_prep_page", lab_prep_id=form.lab_prep_id),
                flash=responses.flash("Libraries added to prep!", "success"),
            )
        return route