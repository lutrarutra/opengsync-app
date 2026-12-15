import pandas as pd
from fastapi import Depends, Response

from opengsync_db import categories as C, SyncSession

from ....core import dependencies
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from ...common import mux_annotation
from .MuxStepForm import MuxStepForm


class OligoMuxForm(MuxStepForm):
    """Oligo cell tagging (CMO/HTO/LMO) and antibody hashing: a kit oligo or a custom one per sample in a pool."""
    template_path = "workflows/sample_links/oligo-mux.html"
    mux_types = (C.MUXType.TENX_OLIGO, C.MUXType.TENX_ABC_HASH)
    value_columns = {"barcode": "mux_barcode", "pattern": "mux_pattern", "read": "mux_read"}
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(columns=mux_annotation.oligo_columns(), allow_new_rows=False)

    def mux_table(self) -> pd.DataFrame:
        # Links keep the oligo itself, not the kit it came from
        table = super().mux_table()
        table["kit_id"] = None
        table["feature"] = None
        return table

    def validate_mux(self, df: pd.DataFrame, session: SyncSession) -> None:
        mux_annotation.validate_oligo(self.spreadsheet, df, session)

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
