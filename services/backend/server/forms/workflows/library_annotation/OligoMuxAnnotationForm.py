import pandas as pd
from fastapi import Depends, Response

from opengsync_db import categories as C, SyncSession

from ....core import exceptions as exc, dependencies
from ....components import inputs
from ....utils import parsing
from ...HTMXForm import RouteFunc, FormFunc, htmx_route
from ...common import kit_columns, mux_annotation
from .LibraryAnnotationWorkflow import LibraryAnnotationWorkflow, LibraryAnnotationWorkflowStep

class OligoMuxAnnotationForm(LibraryAnnotationWorkflowStep):
    workflow: LibraryAnnotationWorkflow
    template_path = "workflows/library_annotation/sas-oligo_mux_annotation.html"
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(columns=[])

    @classmethod
    def is_abc_hashed(cls, workflow: LibraryAnnotationWorkflow) -> bool:
        """Antibody hashtags in the antibody capture library, also within on-chip channels (TENX_OCM_ABC_HASH)."""
        mux_type_id = workflow.metadata.get("mux_type_id")
        return mux_type_id is not None and C.MUXType.get(mux_type_id).is_abc_hash

    @classmethod
    def is_on_chip(cls, workflow: LibraryAnnotationWorkflow) -> bool:
        """Hashtags within on-chip channels: unique per channel, whose barcodes the step before set."""
        return workflow.metadata.get("mux_type_id") == C.MUXType.TENX_OCM_ABC_HASH.id

    @classmethod
    def is_applicable(cls, workflow: "LibraryAnnotationWorkflow") -> bool:
        if cls.is_abc_hashed(workflow):
            return True
        return bool(workflow.tables["library_table"]["library_type_id"].isin([C.LibraryType.TENX_MUX_OLIGO.id]).any())
    
    @classmethod
    def get_mux_table(cls, sample_pooling_table: pd.DataFrame) -> pd.DataFrame:
        df = sample_pooling_table.copy()
        if "mux_read" not in df.columns:
            df["mux_read"] = None
        if "mux_pattern" not in df.columns:
            df["mux_pattern"] = None
        if "mux_barcode" not in df.columns:
            df["mux_barcode"] = None

        if "mux_ocm_barcode" not in df.columns:
            df["mux_ocm_barcode"] = None

        mux_data = {
            "sample_name": [],
            "sample_pool": [],
            "ocm_barcode_id": [],
            "barcode": [],
            "pattern": [],
            "read": [],
        }
        for (sample_name, sample_pool, ocm_barcode, mux_barcode, mux_pattern, mux_read), _ in df.groupby(["sample_name", "sample_pool", "mux_ocm_barcode", "mux_barcode", "mux_pattern", "mux_read"], dropna=False, sort=False):
            mux_data["sample_name"].append(sample_name)
            mux_data["sample_pool"].append(sample_pool)
            mux_data["ocm_barcode_id"].append(ocm_barcode)
            mux_data["barcode"].append(mux_barcode)
            mux_data["pattern"].append(mux_pattern)
            mux_data["read"].append(mux_read)

        return pd.DataFrame(mux_data)

    def __init__(self, workflow: LibraryAnnotationWorkflow) -> None:
        super().__init__(workflow)
        for column in mux_annotation.oligo_columns(ocm=OligoMuxAnnotationForm.is_on_chip(workflow)):
            self.spreadsheet.add_column(column)
        self.spreadsheet.configure(csrf_token=self.csrf_token_value, post_url=self.post_url)
        pooling_table = workflow.tables["sample_pooling_table"]
        pooling_table = pooling_table[pooling_table["mux_type_id"].isin([mux_type.id for mux_type in C.MUXType.oligo_types()])]
        self.spreadsheet.set_data(OligoMuxAnnotationForm.get_mux_table(pooling_table))
    
    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: OligoMuxAnnotationForm = Depends(OligoMuxAnnotationForm.Init()),
        ) -> Response:
            df = form.workflow.tables["sample_pooling_table"].drop_duplicates(subset=["sample_name", "sample_pool"])
            df = df.rename(columns={
                "mux_kit": "kit", "mux_feature": "feature", "mux_barcode": "barcode",
                "mux_pattern": "pattern", "mux_read": "read", "mux_ocm_barcode": "ocm_barcode_id",
            })
            # Kit oligos are re-resolved from 'Kit' + 'Feature'; keep the row as the user entered it
            df.loc[df["kit"].notna(), ["barcode", "pattern", "read"]] = None
            df["kit_id"] = kit_columns.ids_column(df, "kit")
            form.spreadsheet.set_data(df)
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: OligoMuxAnnotationForm = Depends(OligoMuxAnnotationForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session)
        ) -> Response:
            df = form.spreadsheet.data
            # Within on-chip channels, a hashtag is unique per channel
            ocm_barcodes = None
            if OligoMuxAnnotationForm.is_on_chip(form.workflow):
                # The read-only column is the step before's, not what was posted
                pooling_table = form.workflow.tables["sample_pooling_table"]
                df["ocm_barcode_id"] = parsing.map_columns(df, pooling_table, ["sample_name", "sample_pool"], "mux_ocm_barcode")
                ocm_barcodes = "ocm_barcode_id"
            custom_feature, kit_feature = mux_annotation.validate_oligo(form.spreadsheet, df, session, subpool_column=ocm_barcodes)
            form.assert_valid()
            
            df["custom_feature"] = custom_feature
            df["kit_feature"] = kit_feature

            sample_pooling_table = form.workflow.tables["sample_pooling_table"]

            sample_pooling_table["mux_barcode"] = None
            sample_pooling_table["mux_pattern"] = None
            sample_pooling_table["mux_read"] = None
            sample_pooling_table["mux_kit"] = None
            sample_pooling_table["mux_feature"] = None

            for _, row in df.iterrows():
                sample_name = row["sample_name"]
                sample_pool = row["sample_pool"]
                sample_pooling_table.loc[(sample_pooling_table["sample_name"] == sample_name) & (sample_pooling_table["sample_pool"] == sample_pool), "mux_barcode"] = row["barcode"]
                sample_pooling_table.loc[(sample_pooling_table["sample_name"] == sample_name) & (sample_pooling_table["sample_pool"] == sample_pool), "mux_pattern"] = row["pattern"]
                sample_pooling_table.loc[(sample_pooling_table["sample_name"] == sample_name) & (sample_pooling_table["sample_pool"] == sample_pool), "mux_read"] = row["read"]
                sample_pooling_table.loc[(sample_pooling_table["sample_name"] == sample_name) & (sample_pooling_table["sample_pool"] == sample_pool), "mux_kit"] = row["kit"]
                sample_pooling_table.loc[(sample_pooling_table["sample_name"] == sample_name) & (sample_pooling_table["sample_pool"] == sample_pool), "mux_feature"] = row["feature"]

            if OligoMuxAnnotationForm.is_abc_hashed(form.workflow):
                # TENX_ABC_HASH or, within on-chip channels, TENX_OCM_ABC_HASH
                sample_pooling_table["mux_type_id"] = form.workflow.metadata["mux_type_id"]
            else:
                sample_pooling_table["mux_type_id"] = C.MUXType.TENX_OLIGO.id

            library_table_data = {
                "library_name": [],
                "sample_name": [],
                "library_type": [],
                "library_type_id": [],
            }

            service_type_enum = C.ServiceType.get(form.workflow.metadata["service_type_id"])

            def add_library(sample_pool: str, library_type: C.LibraryType):
                library_table_data["library_name"].append(f"{sample_pool}_{library_type.identifier}")
                library_table_data["sample_name"].append(sample_pool)
                library_table_data["library_type"].append(library_type.name)
                library_table_data["library_type_id"].append(library_type.id)

            for (sample_pool,), _ in sample_pooling_table.groupby(["sample_pool"], sort=False):
                for library_type in service_type_enum.library_types:
                    add_library(sample_pool, library_type)

                if form.workflow.metadata["antibody_capture"]:
                    if service_type_enum in C.ServiceType.get_flex_services():
                        add_library(sample_pool, C.LibraryType.TENX_SC_ABC_FLEX)
                    else:
                        add_library(sample_pool, C.LibraryType.TENX_ANTIBODY_CAPTURE)

                if form.workflow.metadata["vdj_b"]:
                    add_library(sample_pool, C.LibraryType.TENX_VDJ_B)

                if form.workflow.metadata["vdj_t"]:
                    add_library(sample_pool, C.LibraryType.TENX_VDJ_T)

                if form.workflow.metadata["vdj_t_gd"]:
                    add_library(sample_pool, C.LibraryType.TENX_VDJ_T_GD)

                if form.workflow.metadata["crispr_screening"]:
                    add_library(sample_pool, C.LibraryType.TENX_CRISPR_SCREENING)

            library_table = pd.DataFrame(library_table_data)
            library_table["seq_depth"] = None
                    
            kit_table = df[df["kit"].notna()][["kit", "kit_id"]].drop_duplicates().copy()
            kit_table["type_id"] = C.FeatureType.CMO.id

            if kit_table.shape[0] > 0:
                if (existing_kit_table := form.workflow.tables.get("kit_table")) is None:
                    form.workflow.tables["kit_table"] = kit_table
                else:
                    kit_table = pd.concat([kit_table[kit_table["type_id"] != C.FeatureType.CMO.id], existing_kit_table])
                    form.workflow.tables["kit_table"] = kit_table
            
            form.workflow.tables["sample_pooling_table"] = sample_pooling_table
            return form.workflow.get_next_step(form).make_response()
        return route

