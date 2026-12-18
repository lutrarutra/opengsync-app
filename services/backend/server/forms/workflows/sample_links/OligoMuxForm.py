import pandas as pd
from fastapi import Depends, Response

from opengsync_db import categories as C, SyncSession

from ....core import dependencies
from ....utils import parsing
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from ...common import mux_annotation
from .MuxStepForm import MuxStepForm


class OligoMuxForm(MuxStepForm):
    """Oligo cell tagging (CMO/HTO/LMO) and antibody hashing: a kit oligo or a custom one per sample in a pool."""
    template_path = "workflows/sample_links/oligo-mux.html"
    mux_types = C.MUXType.oligo_types()
    value_columns = {"barcode": "mux_barcode", "pattern": "mux_pattern", "read": "mux_read"}
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(columns=[], allow_new_rows=False)

    def has_on_chip(self) -> bool:
        """Hashtags within on-chip channels (TENX_OCM_ABC_HASH): unique per channel, set in the step before."""
        return bool(self.rows()["mux_type_id"].eq(C.MUXType.TENX_OCM_ABC_HASH.id).any())

    def setup_columns(self) -> None:
        for column in mux_annotation.oligo_columns(ocm=self.has_on_chip()):
            self.spreadsheet.add_column(column)

    def mux_table(self) -> pd.DataFrame:
        # Links keep the oligo itself, not the kit it came from
        table = super().mux_table()
        rows = self.display_rows(self.rows()).drop_duplicates(subset=["sample_label", "sample_pool"])
        table["ocm_barcode_id"] = rows["mux_ocm_barcode"].values
        table["kit_id"] = None
        table["feature"] = None
        return table

    def validate_mux(self, df: pd.DataFrame, session: SyncSession) -> None:
        # The on-chip barcodes are the links', not the posted read-only column
        df["ocm_barcode_id"] = parsing.map_columns(df, self.mux_table(), ["sample_name", "sample_pool"], "ocm_barcode_id")
        mux_annotation.validate_oligo(self.spreadsheet, df, session, subpool_column="ocm_barcode_id")

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(form: "OligoMuxForm" = Depends(OligoMuxForm.Init())) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "OligoMuxForm" = Depends(OligoMuxForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            return form.submit(session)
        return route
