from fastapi import Depends, Response

from opengsync_db import categories as C

from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from .LibraryCancelWorkflow import LibraryCancelWorkflowStep

STATUSES = (C.LibraryStatus.REJECTED, C.LibraryStatus.FAILED, C.LibraryStatus.ARCHIVED)


class CancelStatusForm(LibraryCancelWorkflowStep):
    template_path = "workflows/library_cancel/status.html"
    status = inputs.selectable.SelectableInputField(
        "New Status", options=[(status.id, status.display_name) for status in STATUSES],
    )
    comment = inputs.string.TextAreaInputField(
        "Comment", required=False, max_length=512,  # the length kept in the status history
        description="Added to every request of the selected libraries, where the customer can read it, and to the status history.",
    )

    def prepare_context(self) -> None:
        self._context["num_libraries"] = len(self.workflow.metadata.get("library_ids", []))

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "CancelStatusForm" = Depends(CancelStatusForm.Init()),
        ) -> Response:
            form.status.data = form.workflow.metadata.get("status_id")
            form.comment.data = form.workflow.metadata.get("comment")
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "CancelStatusForm" = Depends(CancelStatusForm.Validate()),
        ) -> Response:
            if form.status.data not in {status.id for status in STATUSES}:
                form.status.errors.append("Choose one of the listed statuses.")
                form.assert_valid()
            form.workflow.metadata["status_id"] = form.status.data
            form.workflow.metadata["comment"] = form.comment.data or None
            return form.workflow.get_next_step(form).make_response()
        return route
