import pandas as pd
from fastapi import Depends, Response

from opengsync_db import categories as C, SyncSession

from ....core import dependencies
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from ...common import mux_annotation
from .MuxStepForm import MuxStepForm


class FlexMuxForm(MuxStepForm):
    """Flex probe barcodes 'BC<nnn>'; Flex antibody capture libraries carry them as 'AB<nnn>'."""
    template_path = "workflows/sample_links/flex-mux.html"
    mux_types = (C.MUXType.TENX_FLEX_PROBE,)
    value_columns = {"barcode_id": "mux_barcode"}
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(columns=mux_annotation.flex_columns(), allow_new_rows=False)

    @staticmethod
    def _abc(rows: pd.DataFrame) -> pd.Series:
        return rows["library_type_id"] == C.LibraryType.TENX_SC_ABC_FLEX.id

    def display_rows(self, rows: pd.DataFrame) -> pd.DataFrame:
        # Probe barcodes as the gene expression libraries have them, from an antibody capture library only without one
        rows = rows.copy()
        abc = self._abc(rows)
        rows["mux_barcode"] = rows["mux_barcode"].astype(object)
        rows.loc[abc, "mux_barcode"] = mux_annotation.flex_gex_barcodes(rows.loc[abc, "mux_barcode"].astype("string")).astype(object)
        return pd.concat([rows[~abc], rows[abc]])

    def validate_mux(self, df: pd.DataFrame, session: SyncSession) -> None:
        rows = self.rows()
        max_barcode = {
            pool: mux_annotation.FLEX_MAX_BARCODE.get(int(service_type_id))
            for pool, service_type_id in zip(rows["sample_pool"], rows["service_type_id"])
        }
        mux_annotation.validate_flex(self.spreadsheet, df, df["sample_pool"].map(max_barcode))

    def apply(self, df: pd.DataFrame) -> None:
        super().apply(df)
        link_table = self.workflow.tables["link_table"]
        rows = self.rows()
        abc = rows.index[self._abc(rows)]
        link_table.loc[abc, "mux_barcode"] = mux_annotation.flex_abc_barcodes(link_table.loc[abc, "mux_barcode"].astype("string")).astype(object)
        self.workflow.tables["link_table"] = link_table

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(form: "FlexMuxForm" = Depends(FlexMuxForm.Init())) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "FlexMuxForm" = Depends(FlexMuxForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            return form.submit(session)
        return route
