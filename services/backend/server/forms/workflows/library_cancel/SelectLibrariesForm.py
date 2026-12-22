from fastapi import Depends, Response

from opengsync_db import SyncSession, categories as C

from ....core import dependencies, exceptions as exc
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from .LibraryCancelWorkflow import LibraryCancelWorkflowStep, LibraryCancelWorkflow, EXPIRED


class SelectLibrariesForm(LibraryCancelWorkflowStep):
    template_path = "workflows/library_cancel/select-libraries.html"
    # The status is only the filter the table starts with: libraries of any status can be cancelled
    selected_library_ids = inputs.tables.LibrarySelectTableField(
        "Libraries", "library-cancel", status_in=[C.LibraryStatus.POOLED], select_all=True, required=True,
    )

    def __init__(self, workflow: LibraryCancelWorkflow) -> None:
        super().__init__(workflow=workflow)
        if self.workflow.seq_request_id is not None:
            self.selected_library_ids.query_params["seq_request_id"] = self.workflow.seq_request_id

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "SelectLibrariesForm" = Depends(SelectLibrariesForm.Init()),
        ) -> Response:
            library_ids = form.workflow.metadata.get("library_ids")
            if library_ids is None:
                raise exc.BadRequestException(EXPIRED)
            form.selected_library_ids.data = library_ids
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "SelectLibrariesForm" = Depends(SelectLibrariesForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
            user_id: int = Depends(dependencies.require_user_id),
        ) -> Response:
            libraries = form.selected_library_ids.get_selected_libraries(session)
            form.workflow.check_libraries(session, form, user_id, libraries)
            form.workflow.metadata["library_ids"] = list(dict.fromkeys(library.id for library in libraries))
            return form.workflow.get_next_step(form).make_response()
        return route
