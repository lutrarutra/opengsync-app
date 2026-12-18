import pandas as pd
import sqlalchemy as sa
from fastapi import Depends, Response

from opengsync_db import models, queries as Q, SyncSession

from ....core import dependencies, exceptions as exc
from ....components import inputs
from ...HTMXForm import RouteFunc, htmx_route
from ...common import sample_edit
from .SampleEditWorkflow import SampleEditWorkflowStep, SampleEditWorkflow, EXPIRED


class SelectSamplesForm(SampleEditWorkflowStep):
    template_path = "workflows/sample_edit/select-samples.html"
    selected_sample_ids = inputs.tables.SampleSelectTableField(
        "Samples", "sample-edit", select_all=True, required=True,
    )

    def __init__(self, workflow: SampleEditWorkflow) -> None:
        super().__init__(workflow=workflow)
        # Only the samples the user may edit are listed
        self.selected_sample_ids.query_params["editable"] = True
        if self.workflow.project_id is not None:
            self.selected_sample_ids.query_params["project_id"] = self.workflow.project_id
        if self.workflow.seq_request_id is not None:
            self.selected_sample_ids.query_params["seq_request_id"] = self.workflow.seq_request_id

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: "SelectSamplesForm" = Depends(SelectSamplesForm.Init()),
        ) -> Response:
            sample_table = form.workflow.tables.get("sample_table")
            if sample_table is None:
                raise exc.BadRequestException(EXPIRED)
            form.selected_sample_ids.data = sample_table["sample_id"].tolist()
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "SelectSamplesForm" = Depends(SelectSamplesForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            sample_ids = list(dict.fromkeys(form.selected_sample_ids.data))

            # Every selected sample must belong to the context (project or request) and be visible
            in_context = set(session.scalars(
                Q.sample.select(
                    project_id=form.workflow.project_id,
                    seq_request_id=form.workflow.seq_request_id,
                    viewer_id=form.workflow.user.id,
                ).with_only_columns(models.Sample.id).where(models.Sample.id.in_(sample_ids))
            ))
            if missing := [sample_id for sample_id in sample_ids if sample_id not in in_context]:
                form.add_general_error(f"Samples {', '.join(map(str, missing))} do not belong to this project/request.")
                raise exc.FormValidationException(form)

            if locked := sample_edit.not_editable(session, form.workflow.user.id, sample_ids):
                form.add_general_error(f"{sample_edit.not_editable_reason(form.workflow.user)} {', '.join(locked)}")
                raise exc.FormValidationException(form)

            samples = session.scalars(
                sa.select(models.Sample).where(models.Sample.id.in_(sample_ids)).order_by(models.Sample.id)
            ).all()
            sample_table = pd.DataFrame({
                "sample_id": [sample.id for sample in samples],
                "name": [sample.name for sample in samples],
                "project_id": [sample.project_id for sample in samples],
                "organism_id": [sample.organism_id for sample in samples],
            })
            form.workflow.tables["sample_table"] = sample_table
            return form.workflow.get_next_step(form).make_response()
        return route
