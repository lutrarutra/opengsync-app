from fastapi import Depends, Response
from sqlalchemy import orm
import pandas as pd

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ....core import dependencies
from ....components import inputs
from ....utils import prep_table as prep_table_utils
from ...HTMXForm import RouteFunc, htmx_route
from .ReindexWorkflow import ReindexWorkflowStep, ReindexWorkflow, PREP_TABLE_LIBRARY_ORDER


def _append_barcode_row(
    data: dict[str, list],
    library: models.Library,
    index: models.LibraryIndex | None = None,
) -> None:
    data["library_id"].append(library.id)
    data["library_name"].append(library.name)
    data["library_type"].append(library.type)
    data["index_well"].append(None)
    if index is None:
        data["kit_i7"].append(None)
        data["kit_i5"].append(None)
        data["name_i7"].append(None)
        data["name_i5"].append(None)
        data["sequence_i7"].append(None)
        data["sequence_i5"].append(None)
        return
    data["kit_i7"].append(index.index_kit_i7.identifier if index.index_kit_i7 else None)
    data["kit_i5"].append(index.index_kit_i5.identifier if index.index_kit_i5 else None)
    data["name_i7"].append(index.name_i7)
    data["name_i5"].append(index.name_i5)
    data["sequence_i7"].append(index.sequence_i7)
    data["sequence_i5"].append(index.sequence_i5)


PREP_TABLE_BARCODE_COLUMNS = prep_table_utils.BARCODE_COLUMNS


def _fill_from_prep_table(df: pd.DataFrame, prep_table: pd.DataFrame) -> pd.DataFrame:
    """Fill well, kit and name of libraries without a stored barcode from the lab prep's
    uploaded prep table, as legacy ``CommonBarcodeInputForm`` did for reindex, one row per index.
    Sequences typed into the prep table (no kit) are carried over too."""
    prep_rows = prep_table.drop_duplicates(subset="library_id", keep="first").set_index("library_id")

    unindexed = df["sequence_i7"].isna() & (df["library_type"] != C.LibraryType.TENX_SC_ATAC)
    rows: list[dict] = []
    for idx, row in df.iterrows():
        library_id = row["library_id"]
        if not unindexed[idx] or library_id not in prep_rows.index:
            rows.append(row.to_dict())
            continue
        # Files uploaded before the upload validated barcodes may not parse cleanly; use what can be read
        index_rows = prep_table_utils.parse_barcodes(prep_rows.loc[library_id]).rows()
        if not index_rows:
            rows.append(row.to_dict())
            continue
        for index_row in index_rows:
            rows.append({**row.to_dict(), **{col: row[col] if pd.notna(row[col]) else index_row[col] for col in PREP_TABLE_BARCODE_COLUMNS}})
    return pd.DataFrame(rows, columns=df.columns)


class SelectSamplesForm(ReindexWorkflowStep):
    template_path = "workflows/reindex/select-samples.html"
    selected_library_ids = inputs.tables.LibrarySelectTableField(
        "Libraries", "reindex", select_all=True, required=True,
    )

    def __init__(self, workflow: ReindexWorkflow) -> None:
        super().__init__(workflow=workflow)
        if self.workflow.seq_request_id is not None:
            self.selected_library_ids.query_params["seq_request_id"] = self.workflow.seq_request_id
        if self.workflow.lab_prep_id is not None:
            self.selected_library_ids.query_params["lab_prep_id"] = self.workflow.lab_prep_id
        if self.workflow.pool_id is not None:
            self.selected_library_ids.query_params["pool_id"] = self.workflow.pool_id
        # a lab prep's checklist starts this workflow as its 'Index Libraries' step
        self._context["title"] = "Index Libraries" if self.workflow.lab_prep_id is not None else "Reindex"

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "SelectSamplesForm" = Depends(SelectSamplesForm.Init()),
        ) -> Response:
            if (library_table := form.workflow.tables.get("library_table")) is not None:
                form.selected_library_ids.data = library_table["library_id"].unique().tolist()
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "SelectSamplesForm" = Depends(SelectSamplesForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            barcode_table_data: dict[str, list] = {
                "library_id": [],
                "library_name": [],
                "index_well": [],
                "kit_i7": [],
                "kit_i5": [],
                "name_i7": [],
                "name_i5": [],
                "sequence_i7": [],
                "sequence_i5": [],
                "library_type": [],
            }

            library_table_data: dict[str, list] = {
                "library_id": [],
                "library_name": [],
                "library_type": [],
            }

            libraries = form.selected_library_ids.get_selected_libraries(
                session,
                seq_request_id=form.workflow.seq_request_id,
                lab_prep_id=form.workflow.lab_prep_id,
                pool_id=form.workflow.pool_id,
                options=[
                    orm.selectinload(models.Library.indices).selectinload(models.LibraryIndex.index_kit_i7),
                    orm.selectinload(models.Library.indices).selectinload(models.LibraryIndex.index_kit_i5),
                ],
            )
            # By library id: the selection field sorts the selected ids
            for library in libraries:
                library_table_data["library_id"].append(library.id)
                library_table_data["library_name"].append(library.name)
                library_table_data["library_type"].append(library.type)
                if library.indices:
                    for index in library.indices:
                        _append_barcode_row(barcode_table_data, library, index)
                else:
                    _append_barcode_row(barcode_table_data, library)

            df = pd.DataFrame(barcode_table_data).astype({col: object for col in PREP_TABLE_BARCODE_COLUMNS})
            prep_table_library_order: list[int] = []
            if form.workflow.lab_prep_id is not None:
                lab_prep = session.get_one(
                    Q.lab_prep.select(id=form.workflow.lab_prep_id),
                    options=[orm.selectinload(models.LabPrep.prep_file)],
                )
                if (prep_table := prep_table_utils.read_prep_table(lab_prep)) is not None:
                    df = _fill_from_prep_table(df, prep_table)
                    prep_table_library_order = prep_table_utils.library_order(prep_table)
            # The barcode steps warn when the prep table lists the libraries in another order
            form.workflow.metadata[PREP_TABLE_LIBRARY_ORDER] = prep_table_library_order
            form.workflow.bind_context()
            form.workflow.tables["library_table"] = pd.DataFrame(library_table_data)
            form.workflow.tables["barcode_table"] = df[df["library_type"] != C.LibraryType.TENX_SC_ATAC].copy()
            form.workflow.tables["tenx_atac_barcode_table"] = df[df["library_type"] == C.LibraryType.TENX_SC_ATAC].copy()
            return form.workflow.get_next_step(form).make_response()
        return route