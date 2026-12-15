from fastapi import Depends, Response

from opengsync_db import categories as C

from ....core import responses, exceptions as exc
from ....utils import parsing
from ....components import inputs
from ...HTMXForm import RouteFunc, FormFunc, htmx_route
from ...common import mux_annotation
from .LibraryAnnotationWorkflow import LibraryAnnotationWorkflow, LibraryAnnotationWorkflowStep

class OCMAnnotationForm(LibraryAnnotationWorkflowStep):
    workflow: LibraryAnnotationWorkflow
    template_path = "workflows/library_annotation/sas-ocm_annotation.html"
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(columns=mux_annotation.ocm_columns())

    allowed_barcodes = mux_annotation.OCM_BARCODES

    @classmethod
    def is_applicable(cls, workflow: "LibraryAnnotationWorkflow") -> bool:
        return (
            workflow.header["submission_type_id"] in [C.SubmissionType.POOLED_LIBRARIES.id, C.SubmissionType.UNPOOLED_LIBRARIES.id] and
            (workflow.metadata["mux_type_id"] == C.MUXType.TENX_ON_CHIP.id)
        )

    def __init__(self, workflow: LibraryAnnotationWorkflow) -> None:
        super().__init__(workflow)
        self.spreadsheet.configure(csrf_token=self.csrf_token_value, post_url=self.post_url)
        self.sample_pooling_table = workflow.tables["sample_pooling_table"]
        # One row per sample in each pool, not per sample x library type
        self.spreadsheet.set_data(self.sample_pooling_table.drop_duplicates(subset=["sample_name", "sample_pool"]))


    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: OCMAnnotationForm = Depends(OCMAnnotationForm.Init()),
        ) -> Response:
            df = form.workflow.tables["sample_pooling_table"].drop_duplicates(subset=["sample_name", "sample_pool"])
            df["barcode_id"] = df["mux_barcode"]
            form.spreadsheet.set_data(df)
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: OCMAnnotationForm = Depends(OCMAnnotationForm.Validate()),
        ) -> Response:
            df = form.spreadsheet.data
            mux_annotation.validate_ocm(form.spreadsheet, df)
            form.assert_valid()
            
            form.sample_pooling_table["mux_barcode"] = parsing.map_columns(form.sample_pooling_table, df, idx_columns=["sample_name", "sample_pool"], col="barcode_id")
            form.workflow.tables["sample_pooling_table"] = form.sample_pooling_table

            # library_table from the previous step already has one library per pool and type (legacy
            # rebuilt it here from the service's library types and discarded it; for CUSTOM that is empty)
            return form.workflow.get_next_step(form).make_response()
        return route

