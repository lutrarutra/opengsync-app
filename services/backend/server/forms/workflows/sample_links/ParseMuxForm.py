import pandas as pd
from fastapi import Depends, Response

from opengsync_db import categories as C, SyncSession

from ....core import dependencies
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from ...common import mux_annotation
from .MuxStepForm import MuxStepForm


class ParseMuxForm(MuxStepForm):
    template_path = "workflows/sample_links/parse-mux.html"
    mux_types = (C.MUXType.PARSE_WELLS,)
    value_columns = {"well": "mux_barcode"}
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(columns=mux_annotation.parse_columns(), allow_new_rows=False)

    def validate_mux(self, df: pd.DataFrame, session: SyncSession) -> None:
        mux_annotation.validate_parse(self.spreadsheet, df)

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(form: "ParseMuxForm" = Depends(ParseMuxForm.Init())) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "ParseMuxForm" = Depends(ParseMuxForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            return form.submit(session)
        return route
