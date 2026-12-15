import pandas as pd
from fastapi import Depends, Response
from sqlalchemy import orm

from opengsync_db import models, SyncSession

from ....core import dependencies, exceptions as exc
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from .SampleLinksWorkflow import SampleLinksWorkflowStep, SampleLinksWorkflow, EXPIRED


def _pool_labels(library_table: pd.DataFrame) -> list[str]:
    """Sample pool names, with the request where the same name is a pool of several requests."""
    requests_per_pool = library_table.groupby("sample_name")["seq_request_id"].nunique(dropna=False)
    return [
        f"{name} [request {request_id}]" if requests_per_pool[name] > 1 else name
        for name, request_id in zip(library_table["sample_name"], library_table["seq_request_id"])
    ]


class SelectLibrariesForm(SampleLinksWorkflowStep):
    template_path = "workflows/sample_links/select-libraries.html"
    selected_library_ids = inputs.tables.LibrarySelectTableField(
        "Libraries", "sample-links", select_all=True, required=True,
    )

    def __init__(self, workflow: SampleLinksWorkflow) -> None:
        super().__init__(workflow=workflow)
        if self.workflow.seq_request_id is not None:
            self.selected_library_ids.query_params["seq_request_id"] = self.workflow.seq_request_id
        if self.workflow.lab_prep_id is not None:
            self.selected_library_ids.query_params["lab_prep_id"] = self.workflow.lab_prep_id

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "SelectLibrariesForm" = Depends(SelectLibrariesForm.Init()),
        ) -> Response:
            library_table = form.workflow.tables.get("library_table")
            if library_table is None:
                raise exc.BadRequestException(EXPIRED)
            form.selected_library_ids.data = [int(library_id) for library_id in library_table["library_id"]]
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "SelectLibrariesForm" = Depends(SelectLibrariesForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            # Ids outside the request/prep the selection was filtered by are not found (404)
            libraries = form.selected_library_ids.get_selected_libraries(
                session, options=[orm.selectinload(models.Library.sample_links)],
                seq_request_id=form.workflow.seq_request_id, lab_prep_id=form.workflow.lab_prep_id,
            )

            library_table = pd.DataFrame({
                "library_id": [library.id for library in libraries],
                "library_name": [library.name for library in libraries],
                "sample_name": [library.sample_name for library in libraries],
                "library_type_id": [library.type.id for library in libraries],
                "service_type_id": [library.service_type.id for library in libraries],
                "mux_type_id": pd.array([library.mux_type.id if library.mux_type is not None else None for library in libraries], dtype="Int64"),
                "status_id": [library.status.id for library in libraries],
                "seq_request_id": pd.array([library.seq_request_id for library in libraries], dtype="Int64"),
            })
            library_table["sample_pool"] = _pool_labels(library_table)

            links = [link for library in libraries for link in library.sample_links]
            original_links = pd.DataFrame({
                "library_id": [link.library_id for link in links],
                "sample_id": pd.array([link.sample_id for link in links], dtype="Int64"),
                "sample_name": [link.sample.name for link in links],
                "project_id": pd.array([link.sample.project_id for link in links], dtype="Int64"),
                "organism_id": pd.array([link.sample.organism_id for link in links], dtype="Int64"),
                **{
                    column: [(link.mux or {}).get(column.removeprefix("mux_")) for link in links]
                    for column in ("mux_barcode", "mux_pattern", "mux_read")
                },
            })

            form.workflow.tables["library_table"] = library_table
            form.workflow.tables["original_links"] = original_links
            return form.workflow.get_next_step(form).make_response()
        return route
