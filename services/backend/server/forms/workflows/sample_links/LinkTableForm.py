from typing import Sequence, cast

import pandas as pd
from fastapi import Depends, Response
from sqlalchemy import orm

from opengsync_db import models, queries as Q, SyncSession, categories as C

from ....core import dependencies, responses, query_options
from ....core.context import ctx
from ....utils import parsing
from ....components import inputs
from ....components.tables import TextColumn, QueryColumn, InvalidCellValue, DuplicateCellValue
from ...HTMXForm import RouteFunc, htmx_route
from .SampleLinksWorkflow import SampleLinksWorkflowStep, SampleLinksWorkflow, MUX_COLUMNS


def _sample_labels(ids: Sequence[int]) -> dict[int, str]:
    """Samples by name and project; rejected ones too, so that their current links show up."""
    stmt = Q.sample.select().where(models.Sample.id.in_(ids)).options(orm.joinedload(models.Sample.project))
    return {sample.id: query_options.sample_label(sample) for sample in ctx.session.get_all(stmt, limit=None)}


def _sample_keys(sample_ids: pd.Series, sample_names: pd.Series) -> list[str]:
    """Identify a sample by its id, a new one by its name: one name on several rows is one new sample."""
    return [
        f"id:{int(sample_id)}" if pd.notna(sample_id) else f"new:{name}"
        for sample_id, name in zip(sample_ids, sample_names)
    ]


def _sample_labels_unique(link_table: pd.DataFrame) -> list[str]:
    """Sample names, with "[id]" or "[new]" where one name stands for several samples."""
    keys_per_name = link_table.groupby("sample_name")["sample_key"].nunique()
    return [
        name if keys_per_name[name] == 1 else f"{name} [{key.removeprefix('id:') if key.startswith('id:') else 'new'}]"
        for name, key in zip(link_table["sample_name"], link_table["sample_key"])
    ]


class LinkTableForm(SampleLinksWorkflowStep):
    template_path = "workflows/sample_links/link-table.html"
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(
        columns=[
            # Only the libraries selected in the first step, set in __init__
            QueryColumn("library_id", "Library", 300, required=True, url=None, lookup=lambda ids: {}),
            # An existing sample of any project, or the name of a new sample
            QueryColumn(
                "sample_id", "Sample", 400, required=True, url=lambda: responses.url_for("query_all_samples"),
                lookup=_sample_labels, allow_new=True,
                name_column=TextColumn(
                    "sample_name", "Sample", 400, required=True, max_length=models.Sample.name.type.length, min_length=4,
                    clean_up_fnc=parsing.normalize_name,
                    validation_fnc=lambda x: parsing.check_string(x, allowed_special_characters=["_"]),
                ),
            ),
        ],
        allow_new_rows=True,
    )

    def __init__(self, workflow: SampleLinksWorkflow) -> None:
        super().__init__(workflow=workflow)
        library_table = workflow.tables["library_table"]
        self.library_names: dict[int, str] = {
            int(library_id): name for library_id, name in zip(library_table["library_id"], library_table["library_name"])
        }
        library_column = cast(QueryColumn, self.spreadsheet.columns["library_id"])
        library_column.lookup = lambda ids: {i: self.library_names[i] for i in ids if i in self.library_names}
        library_column.set_url(
            lambda: responses.url_for("SampleLinksWorkflow.query_libraries").include_query_params(uuid=workflow.uuid)
        )
        # Shown again as submitted when coming back, else the current links
        if (link_table := workflow.tables.get("link_table")) is None:
            link_table = workflow.tables["original_links"]
        self.spreadsheet.configure(
            csrf_token=self.csrf_token_value, post_url=self.post_url,
            df=link_table[["library_id", "sample_id", "sample_name"]],
        )

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "LinkTableForm" = Depends(LinkTableForm.Init()),
        ) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "LinkTableForm" = Depends(LinkTableForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            df = form.spreadsheet.data
            library_table = form.workflow.tables["library_table"]
            original_links = form.workflow.tables["original_links"]
            df["sample_key"] = _sample_keys(df["sample_id"], df["sample_name"])

            for idx in df.index[df.duplicated(subset=["library_id", "sample_key"], keep=False)]:
                form.spreadsheet.add_error(idx, "sample_id", DuplicateCellValue("The sample is linked to this library more than once."))

            sample_ids = [int(sample_id) for sample_id in df["sample_id"].dropna().unique()]
            samples: dict[int, models.Sample] = {
                sample.id: sample
                for sample in session.get_all(Q.sample.select().where(models.Sample.id.in_(sample_ids)), limit=None)
            } if sample_ids else {}
            original_pairs = set(zip(original_links["library_id"].astype(int), original_links["sample_id"].astype(int)))
            for idx, row in df.iterrows():
                if pd.isna(row["sample_id"]) or pd.isna(row["library_id"]):
                    continue
                sample = samples[int(row["sample_id"])]
                if sample.status == C.SampleStatus.REJECTED and (int(row["library_id"]), sample.id) not in original_pairs:
                    form.spreadsheet.add_error(idx, "sample_id", InvalidCellValue(f"Sample '{sample.name}' is rejected and cannot be linked."))

            num_samples = df.groupby("library_id")["sample_key"].nunique()
            mux_types = dict(zip(library_table["library_id"].astype(int), library_table["mux_type_id"]))
            for library_id, name in form.library_names.items():
                if library_id not in num_samples.index:
                    form.spreadsheet.add_general_error(f"Library '{name}' must keep at least one sample.")
                elif pd.isna(mux_types[library_id]) and num_samples[library_id] > 1:
                    for idx in df.index[df["library_id"].eq(library_id).fillna(False)]:
                        form.spreadsheet.add_error(idx, "library_id", InvalidCellValue(
                            f"Library '{name}' is not multiplexed: it can only have one sample."
                        ))

            form.assert_valid()

            link_table = pd.DataFrame({
                "library_id": df["library_id"].astype(int).values,
                "sample_id": df["sample_id"].astype("Int64").values,
                # The name of an existing sample, not its label
                "sample_name": [
                    samples[int(sample_id)].name if pd.notna(sample_id) else name
                    for sample_id, name in zip(df["sample_id"], df["sample_name"])
                ],
                "project_id": pd.array([
                    samples[int(sample_id)].project_id if pd.notna(sample_id) else None for sample_id in df["sample_id"]
                ], dtype="Int64"),
                "organism_id": pd.array([
                    samples[int(sample_id)].organism_id if pd.notna(sample_id) else None for sample_id in df["sample_id"]
                ], dtype="Int64"),
                "sample_key": df["sample_key"].values,
            })
            link_table["sample_label"] = _sample_labels_unique(link_table)

            # Links that stay keep their multiplexing, shown again in the multiplexing steps
            mux = original_links[["library_id", "sample_id", *MUX_COLUMNS]].copy()
            mux["library_id"] = mux["library_id"].astype(int)
            mux["sample_id"] = mux["sample_id"].astype("Int64")
            link_table = link_table.merge(mux, on=["library_id", "sample_id"], how="left")

            form.workflow.tables["link_table"] = link_table
            return form.workflow.get_next_step(form).make_response()
        return route
