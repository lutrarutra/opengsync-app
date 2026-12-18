from typing import Sequence

import sqlalchemy as sa
from fastapi import Depends, Response
from pydantic import BaseModel

from opengsync_db import models, queries as Q, SyncSession, categories as C, actions

from ....core import dependencies, responses, query_options
from ....core.context import ctx
from ....utils import parsing
from ....components import inputs
from ....components.tables import IntegerColumn, TextColumn, QueryColumn, InvalidCellValue
from ...HTMXForm import RouteFunc, htmx_route
from ...common import sample_columns, sample_edit, library_edit
from .SampleEditWorkflow import SampleEditWorkflowStep, SampleEditWorkflow


def _project_column(user_id: int) -> QueryColumn:
    """The projects the user may put samples in: their draft projects, every project for insiders."""
    def lookup(ids: Sequence[int]) -> dict[int, str]:
        stmt = Q.project.select().where(
            models.Project.id.in_(ids), Q.project.access_level(user_id) >= C.AccessLevel.WRITE,
        )
        return {project.id: query_options.project_label(project) for project in ctx.session.get_all(stmt, limit=None)}

    return QueryColumn(
        "project_id", "Project", 350, required=True,
        url=lambda: responses.url_for("query_editable_projects"), lookup=lookup,
    )


class SampleEditTableForm(SampleEditWorkflowStep):
    template_path = "workflows/sample_edit/table_form.html"
    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(columns=[], allow_new_rows=False)

    def __init__(self, workflow: SampleEditWorkflow) -> None:
        super().__init__(workflow=workflow)
        self.spreadsheet.add_column(IntegerColumn("sample_id", "Sample ID", 100, required=True, read_only=True))
        self.spreadsheet.add_column(TextColumn(
            "name", "Name", 250, required=True,
            max_length=models.Sample.name.type.length, min_length=3,
            validation_fnc=lambda x: parsing.check_string(x, allowed_special_characters=["_", "."]),
        ))
        self.spreadsheet.add_column(_project_column(workflow.user.id))
        self.spreadsheet.add_column(sample_columns.organism_column())
        self.spreadsheet.configure(
            csrf_token=self.csrf_token_value,
            post_url=self.post_url,
            df=self.workflow.tables["sample_table"],
        )

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "SampleEditTableForm" = Depends(SampleEditTableForm.Init()),
        ) -> Response:
            form.spreadsheet.set_data(form.workflow.tables["sample_table"])
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "SampleEditTableForm" = Depends(SampleEditTableForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            class RowSchema(BaseModel):
                sample_id: int
                name: str
                project_id: int
                organism_id: int | None = None
                organism_name: str | None = None

            df = form.spreadsheet.data
            user = form.workflow.user

            # Only the samples chosen in the selection step, and only while the user may still edit them
            selected_ids = set(form.workflow.tables["sample_table"]["sample_id"].tolist())
            if unselected := sorted(set(df["sample_id"].tolist()) - selected_ids):
                form.spreadsheet.add_general_error(f"Samples {', '.join(map(str, unselected))} were not selected.")
                form.assert_valid()
            if locked := sample_edit.not_editable(session, user.id, df["sample_id"].tolist()):
                form.spreadsheet.add_general_error(f"{sample_edit.not_editable_reason(user)} {', '.join(locked)}")
                form.assert_valid()

            sample_columns.check_new_organisms(form.spreadsheet, df)
            form.assert_valid()

            rows = {idx: row for idx, row in parsing.safe_iter(df, RowSchema)}
            samples = {
                sample.id: sample for sample in session.scalars(
                    sa.select(models.Sample).where(models.Sample.id.in_([row.sample_id for row in rows.values()]))
                )
            }

            # Sample names are unique within a project: check the names as they will be after saving
            edited_ids = list(samples.keys())
            for project_id in {row.project_id for row in rows.values()}:
                taken = set(session.scalars(
                    sa.select(models.Sample.name).where(
                        models.Sample.project_id == project_id, models.Sample.id.not_in(edited_ids),
                    )
                ))
                seen: set[str] = set()
                for idx, row in rows.items():
                    if row.project_id != project_id:
                        continue
                    if row.name in taken:
                        form.spreadsheet.add_error(idx, "name", InvalidCellValue(
                            f"The project already has a sample named '{row.name}'."
                        ))
                    elif row.name in seen:
                        form.spreadsheet.add_error(idx, "name", InvalidCellValue(
                            f"'{row.name}' is used twice for the same project."
                        ))
                    seen.add(row.name)
            form.assert_valid()

            # A rename also renames the libraries named after the sample: those must be editable as well
            for idx, row in rows.items():
                sample = samples[row.sample_id]
                if row.name == sample.name:
                    continue
                renamed = [library.id for library in sample_edit.libraries_named_after(session, sample)]
                if blocked := library_edit.not_editable(session, user.id, renamed):
                    form.spreadsheet.add_error(idx, "name", InvalidCellValue(
                        f"Renaming changes the name of libraries you can no longer edit: {', '.join(blocked)}"
                    ))
            form.assert_valid()

            changed = 0
            for row in rows.values():
                sample = samples[row.sample_id]
                organism_changed = row.organism_id is None or row.organism_id != sample.organism_id
                if row.name == sample.name and row.project_id == sample.project_id and not organism_changed:
                    continue
                changed += 1
                # No status changes, so no operation run (they only record status history)
                if organism_changed:
                    sample.organism = (
                        session.get_one(Q.organism.select(id=row.organism_id)) if row.organism_id is not None
                        else actions.get_or_create_organism(session, str(row.organism_name))
                    )
                sample.project_id = row.project_id
                sample_edit.rename(session, sample, row.name)

            form.workflow.complete()
            return responses.htmx_response(
                redirect=form.workflow.next_url,
                flash=responses.flash(f"Changes saved ({changed} sample{'s' if changed != 1 else ''} changed)!", "success"),
            )
        return route
