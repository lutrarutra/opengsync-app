from typing import Self
import os

import pandas as pd
from fastapi import Depends, Response
from loguru import logger

from opengsync_db import models, SyncSession, queries as Q

from opengsync_db.core.blueprints import pd_transforms as T

from ....core import dependencies, responses, config
from ....components import inputs
from ....components.tables.spreadsheet import TextColumn, FloatColumn, DBObjectColumn, InvalidCellValue, MissingCellValue
from ....utils import parsing
from ...HTMXForm import RouteFunc, FormFunc, htmx_route
from .LibraryPoolingWorkflow import LibraryPoolingWorkflow, LibraryPoolingWorkflowStep, NOT_A_POOL, pool_name


class LibraryPoolingForm(LibraryPoolingWorkflowStep):
    workflow: LibraryPoolingWorkflow
    template_path = "workflows/library_pooling/library_pooling.html"
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(
        columns=[
            # Categories are the lab prep's libraries, set in build
            DBObjectColumn(("library_id", "library_name"), "Library", 300, categories={}, required=True, read_only=True),
            TextColumn("pool", "Pool", 300, required=True),
            FloatColumn("num_m_reads_requested", "M Reads Requested", 150, min_value=0),
        ],
        allow_new_rows=False,
    )

    def __init__(self, workflow: LibraryPoolingWorkflow) -> None:
        super().__init__(workflow=workflow)
        self.lab_prep: models.LabPrep | None = None
        self.library_table = pd.DataFrame()
        # locked pools of the prep (loaded on a flow cell or sequenced): their libraries are not in the spreadsheet
        self.locked_pools: list[models.Pool] = []
        # Warnings (prep file, locked pools), shown on Begin (not part of the template context,
        # which make_response() also receives on re-render)
        self.prefill_flashes: list[responses.FlashMessage] = []

    @classmethod
    def build(cls, workflow: LibraryPoolingWorkflow, session: SyncSession) -> Self:
        lab_prep = session.get_one(Q.lab_prep.select(id=workflow.lab_prep_id))
        library_table = T.lab_prep_libraries(
            session.get_pandas(Q.pd.lab_prep_libraries(lab_prep.id), limit=None)
        )
        # a locked pool (loaded on a flow cell or sequenced) keeps its libraries: they are not re-pooled
        locked_pools = [pool for pool in lab_prep.pools if pool.is_locked]
        library_table = library_table[
            ~library_table["pool_id"].isin([pool.id for pool in locked_pools])
        ].reset_index(drop=True)
        flash = None

        if library_table["pool"].isna().any() and lab_prep.prep_file is not None:
            path = os.path.join(config.settings.app_config.media_folder, lab_prep.prep_file.path)
            if not os.path.exists(path):
                logger.warning(f"Lab prep file not found at {path}")
                flash = responses.flash("Lab prep file not found..", "warning")
            else:
                prep_table = pd.read_excel(path, "prep_table")
                prep_table = prep_table.dropna(subset=["library_id", "library_name"])
                if prep_table["library_id"].isna().any() or (~prep_table["library_id"].isin(library_table["library_id"])).any():
                    # one prep table row per index: a library may span several rows
                    if not prep_table.drop_duplicates(subset=["library_id", "library_name"])["library_name"].duplicated().any():
                        flash = responses.flash(
                            "Lab prep file is outdated, library_id mismatch. Attempting to map library_id using library_name. Please re-upload the lab prep file with correct library IDs to avoid potential issues.",
                            "warning",
                        )
                        prep_table["library_id"] = prep_table["library_name"].map(
                            dict(zip(library_table["library_name"], library_table["library_id"]))
                        )
                    else:
                        flash = responses.flash(
                            "Lab prep file is outdated, library_id mismatch. Please re-upload the lab prep file.",
                            "warning",
                        )
                # prep table can have multiple rows per library (one per index): order by first occurrence,
                # take the first pool given; libraries missing from the prep table go last
                prep_table = prep_table.dropna(subset=["library_id"])
                order = {library_id: i for i, library_id in enumerate(prep_table["library_id"].drop_duplicates())}
                library_table = library_table.sort_values(
                    "library_id", key=lambda s: s.map(order), na_position="last", kind="stable"
                ).reset_index(drop=True)
                pools = prep_table.dropna(subset=["pool"]).drop_duplicates(subset="library_id", keep="first")
                library_table["pool"] = parsing.map_columns(library_table, pools, idx_columns="library_id", col="pool")

        def clean_pool_value(value) -> str:
            if pd.isna(value):
                return ""
            try:
                return str(int(value))
            except (TypeError, ValueError):
                pass
            value = str(value).strip()
            prefix = f"{lab_prep.name}_"
            if value.startswith(prefix):
                value = value[len(prefix):]
            return value

        library_table["pool"] = library_table["pool"].apply(clean_pool_value).astype(str)

        # a prefilled pool (e.g. from the prep file) that names a locked pool moves to the next free number
        locked_names = {pool.name for pool in locked_pools}
        used = locked_names | {
            pool_name(lab_prep.name, value) for value in library_table["pool"]
            if value and value.lower() not in NOT_A_POOL
        }
        renamed: dict[str, str] = {}
        number = 1
        for value in library_table["pool"].unique():
            if not value or value.lower() in NOT_A_POOL or pool_name(lab_prep.name, value) not in locked_names:
                continue
            while pool_name(lab_prep.name, str(number)) in used:
                number += 1
            renamed[value] = str(number)
            used.add(pool_name(lab_prep.name, str(number)))
        library_table["pool"] = library_table["pool"].replace(renamed)

        # the pool stores the total of its libraries: prefill each library with an equal share
        pool_sizes = library_table.groupby("pool_id")["library_id"].transform("count")
        library_table["num_m_reads_requested"] = (library_table["num_m_reads_requested"] / pool_sizes).round(4)

        form = cls(workflow=workflow)
        form.lab_prep = lab_prep
        form.library_table = library_table
        form.locked_pools = locked_pools
        flashes = [flash] if flash is not None else []
        if locked_pools:
            flashes.append(responses.flash(
                f"Locked pools (loaded on a flow cell or sequenced) are not re-pooled: "
                f"{', '.join(pool.name for pool in locked_pools)}. "
                "Admins can add a forgotten library to them from the pool page.",
                "warning",
            ))
        form.prefill_flashes = flashes
        form.spreadsheet.columns["Library"].set_categories({
            int(library.library_id): f"{library.library_name} [{library.library_id}]"
            for library in library_table.itertuples()
        })
        form.spreadsheet.configure(
            csrf_token=form.csrf_token_value,
            post_url=form.post_url,
            df=library_table,
        )
        return form

    @classmethod
    def Init(cls) -> FormFunc:
        def dependency(
            workflow: LibraryPoolingWorkflow = Depends(LibraryPoolingWorkflow.Init(cls.__name__)),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> LibraryPoolingForm:
            return cls.build(workflow, session)
        return dependency

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: LibraryPoolingForm = Depends(LibraryPoolingForm.Init()),
        ) -> Response:
            pooling_table = form.workflow.tables.get("pooling_table")
            if pooling_table is not None:
                form.spreadsheet.set_data(pooling_table)
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: LibraryPoolingForm = Depends(LibraryPoolingForm.Validate()),
        ) -> Response:
            df = form.spreadsheet.data
            # no pool given at all: everything goes to one pool named after the prep
            if df.loc[~df["pool"].astype(str).str.strip().str.lower().isin(NOT_A_POOL), "pool"].isna().all():
                df.loc[df["pool"].isna(), "pool"] = form.lab_prep.name if form.lab_prep is not None else "1"

            # per library: required for pooled rows (>= 0 by the column); the pool requests the sum
            for idx, row in df.iterrows():
                pool = str(row["pool"]).strip() if pd.notna(row["pool"]) else ""
                if pool.lower() in ("", "x", "t", "skip"):
                    continue
                num_m_reads = row["num_m_reads_requested"]
                if pd.isna(num_m_reads):
                    form.spreadsheet.add_error(idx, "num_m_reads_requested", MissingCellValue("Number of M reads requested is required"))

            # the Library column only accepts the prep's libraries (id and name), so every row is one of them
            for idx, row in df.iterrows():
                pool = str(row["pool"]).strip().lower() if pd.notna(row["pool"]) else ""
                if pool == "t":
                    form.spreadsheet.add_error(idx, "pool", InvalidCellValue("Requested library cannot be marked as control"))

            # a locked pool takes no libraries here: admins add a forgotten library from its pool page
            locked_names = {pool.name for pool in form.locked_pools}
            for idx, row in df.iterrows():
                value = str(row["pool"]).strip() if pd.notna(row["pool"]) else ""
                if not value or value.lower() in NOT_A_POOL or form.lab_prep is None:
                    continue
                if (name := pool_name(form.lab_prep.name, value)) in locked_names:
                    form.spreadsheet.add_error(idx, "pool", InvalidCellValue(
                        f"Pool '{name}' is locked (loaded on a flow cell or sequenced): choose another pool. "
                        "Admins can add a forgotten library to it from its pool page."
                    ))

            form.assert_valid()

            form.workflow.tables["pooling_table"] = df
            form.workflow.tables["library_table"] = form.library_table
            return form.workflow.get_next_step(form).make_response()
        return route
