from typing import Sequence, cast

import pandas as pd
from fastapi import Depends, Response

from opengsync_db import models, queries as Q, SyncSession, categories as C

from ....core import dependencies, responses, query_options
from ....core.context import ctx
from ....components import inputs
from ....components.tables import TextColumn, QueryColumn, InvalidCellValue
from ...HTMXForm import RouteFunc, htmx_route
from ...common import sample_columns
from .SampleLinksWorkflow import SampleLinksWorkflowStep, SampleLinksWorkflow


def _project_labels(ids: Sequence[int]) -> dict[int, str]:
    stmt = Q.project.select().where(models.Project.id.in_(ids))
    return {project.id: query_options.project_label(project) for project in ctx.session.get_all(stmt, limit=None)}


def _most_common(values: pd.Series) -> int | None:
    values = values.dropna()
    return int(values.mode().iloc[0]) if not values.empty else None


def new_sample_names(link_table: pd.DataFrame) -> list[str]:
    return link_table.loc[link_table["sample_id"].isna(), "sample_name"].drop_duplicates().tolist()


def _prefilled_table(link_table: pd.DataFrame) -> pd.DataFrame:
    """A row per new sample name, with the project and organism most samples of its libraries have."""
    rows = []
    for name in new_sample_names(link_table):
        library_ids = link_table.loc[link_table["sample_id"].isna() & (link_table["sample_name"] == name), "library_id"]
        neighbours = link_table[link_table["library_id"].isin(library_ids) & link_table["sample_id"].notna()]
        rows.append({
            "sample_name": name,
            "project_id": _most_common(neighbours["project_id"]),
            "organism_id": _most_common(neighbours["organism_id"]),
        })
    table = pd.DataFrame(rows, columns=["sample_name", "project_id", "organism_id"])
    table["project_id"] = table["project_id"].astype("Int64")
    table["organism_id"] = table["organism_id"].astype("Int64")
    return table


class NewSamplesForm(SampleLinksWorkflowStep):
    template_path = "workflows/sample_links/new-samples.html"
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(
        columns=[
            TextColumn("sample_name", "Sample", 300, required=True, read_only=True),
            QueryColumn(
                "project_id", "Project", 350, required=True,
                url=lambda: responses.url_for("query_projects"), lookup=_project_labels,
            ),
            sample_columns.organism_column(),
        ],
        allow_new_rows=False,
    )

    def __init__(self, workflow: SampleLinksWorkflow) -> None:
        super().__init__(workflow=workflow)
        link_table = workflow.tables["link_table"]
        self.sample_names = new_sample_names(link_table)
        # Shown again as submitted when coming back with the same new names
        table = workflow.tables.get("new_sample_table")
        if table is None or sorted(table["sample_name"]) != sorted(self.sample_names):
            table = _prefilled_table(link_table)
        self.spreadsheet.configure(csrf_token=self.csrf_token_value, post_url=self.post_url, df=table)

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "NewSamplesForm" = Depends(NewSamplesForm.Init()),
        ) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "NewSamplesForm" = Depends(NewSamplesForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            df = form.spreadsheet.data
            link_table = form.workflow.tables["link_table"]

            if sorted(df["sample_name"]) != sorted(form.sample_names):
                form.spreadsheet.add_general_error(
                    f"The new samples are {', '.join(form.sample_names)}: change them in the previous step."
                )
                form.assert_valid()

            sample_columns.check_new_organisms(form.spreadsheet, df)
            form.assert_valid()

            # A name of a sample of the chosen project is that sample, as when annotating libraries
            df["sample_id"] = pd.array([None] * len(df), dtype="Int64")
            organism_column = cast(QueryColumn, form.spreadsheet.columns["organism_id"])
            for idx, row in df.iterrows():
                sample = session.first(Q.sample.select(name=row["sample_name"], project_id=int(row["project_id"])))
                if sample is None:
                    continue
                if sample.status == C.SampleStatus.REJECTED:
                    form.spreadsheet.add_error(idx, "project_id", InvalidCellValue(
                        f"Sample '{sample.name}' of this project is rejected, please use another name."
                    ))
                    continue
                if pd.isna(row["organism_id"]) or int(row["organism_id"]) != sample.organism_id:
                    submitted = row["organism_name"] if pd.isna(row["organism_id"]) else organism_column.to_name(int(row["organism_id"]))
                    form.spreadsheet.add_error(idx, "organism_id", InvalidCellValue(
                        f"Sample '{sample.name}' of this project is recorded as '{sample.organism.name}', not '{submitted}'."
                    ))
                    continue
                library_ids = link_table.loc[link_table["sample_id"].isna() & (link_table["sample_name"] == sample.name), "library_id"]
                already = link_table[link_table["library_id"].isin(library_ids) & link_table["sample_id"].eq(sample.id).fillna(False)]
                if not already.empty:
                    form.spreadsheet.add_error(idx, "sample_name", InvalidCellValue(
                        f"Sample '{sample.name}' of this project is already linked to the same library in the previous step."
                    ))
                    continue
                df.at[idx, "sample_id"] = sample.id

            form.assert_valid()

            form.workflow.tables["new_sample_table"] = df[["sample_name", "sample_id", "project_id", "organism_id", "organism_name"]]
            return form.workflow.get_next_step(form).make_response()
        return route
