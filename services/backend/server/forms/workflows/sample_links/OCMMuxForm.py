import pandas as pd
from fastapi import Depends, Response

from opengsync_db import categories as C, SyncSession

from ....core import dependencies
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from ...common import mux_annotation
from .MuxStepForm import MuxStepForm


class OCMMuxForm(MuxStepForm):
    template_path = "workflows/sample_links/ocm-mux.html"
    mux_types = C.MUXType.on_chip_types()
    value_columns = {"barcode_id": "mux_barcode"}
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(columns=mux_annotation.ocm_columns(), allow_new_rows=False)

    def link_column(self, column: str, row: pd.Series) -> str:
        # 'mux_ocm_barcode' when the hashtag is 'mux_barcode' (TENX_OCM_ABC_HASH)
        return f"mux_{C.MUXType.get(int(row['mux_type_id'])).ocm_key}"

    def validate_mux(self, df: pd.DataFrame, session: SyncSession) -> None:
        # Hashed samples in an on-chip channel share its barcode
        pool_mux_types = dict(zip(self.rows()["sample_pool"], self.rows()["mux_type_id"]))
        unique = df["sample_pool"].map(lambda pool: pool_mux_types.get(pool) != C.MUXType.TENX_OCM_ABC_HASH.id)
        mux_annotation.validate_ocm(self.spreadsheet, df, unique=unique)

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(form: "OCMMuxForm" = Depends(OCMMuxForm.Init())) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "OCMMuxForm" = Depends(OCMMuxForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            return form.submit(session)
        return route
