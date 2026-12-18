"""Edit Samples: change the name, organism and project of several samples at once.

Steps: select samples → spreadsheet (name, project, organism) → saved in one transaction.

Contexts: a project or a sequencing request (anyone who can see it), or none (insiders). Only samples the user
may edit are offered and saved (``sample_edit.editable``): customers' samples of draft projects, and for
insiders every sample, except that samples with sequenced libraries are admin-only.
"""
from typing import Self

from fastapi import Query, Depends, APIRouter

from opengsync_db import models, queries as Q, SyncSession, categories as C

from ....core import dependencies, exceptions as exc, redis, responses
from ..HTMXWorkflow import HTMXWorkflow, WorkflowFunc
from ..HTMXWorkflowStep import HTMXWorkflowStep
from ...HTMXForm import RouteFunc, FormFunc
from ...common import sample_edit
from .. import sample_edit as wf

EXPIRED = "This sample edit has expired. Please start again."


class SampleEditWorkflowStep(HTMXWorkflowStep):
    workflow: "SampleEditWorkflow"

    @property
    def post_url(self) -> responses.URL:
        return self.PostURL(
            prefix="SampleEditWorkflow",
        ).include_query_params(uuid=self.workflow.uuid, **self.workflow._query_params)

    @classmethod
    def Init(cls: type[Self]) -> FormFunc:
        def dependency(
            workflow: SampleEditWorkflow = Depends(SampleEditWorkflow.Init(cls.__name__)),
        ) -> Self:
            return cls(workflow=workflow)
        return dependency

    @classmethod
    def Validate(cls: type[Self]) -> FormFunc:
        def dependency(
            form: Self = Depends(super(SampleEditWorkflowStep, cls).Validate()),
        ) -> Self:
            return form
        return dependency


class SampleEditWorkflow(HTMXWorkflow):
    def __init__(
        self,
        step: str,
        user: models.User,
        project_id: int | None,
        seq_request_id: int | None,
        r: redis.RedisClient,
        uuid: str | None = None,
    ) -> None:
        super().__init__(uuid=uuid, r=r, step=step)
        self.user = user
        self.project_id = project_id
        self.seq_request_id = seq_request_id
        self._query_params: dict = {}
        if project_id is not None:
            self._query_params["project_id"] = project_id
        if seq_request_id is not None:
            self._query_params["seq_request_id"] = seq_request_id

    @property
    def next_url(self) -> responses.URL:
        if self.project_id is not None:
            return responses.url_for("project_page", project_id=self.project_id)
        if self.seq_request_id is not None:
            return responses.url_for("seq_request_page", seq_request_id=self.seq_request_id)
        return responses.url_for("dashboard")

    @classmethod
    def Init(cls, step: str) -> WorkflowFunc:
        def dependency(
            project_id: int | None = Query(None, description="Project whose samples are edited"),
            seq_request_id: int | None = Query(None, description="Seq request whose samples are edited"),
            uuid: str | None = Query(None, description="The UUID of the workflow state."),
            current_user: models.User = Depends(dependencies.require_user),
            session: SyncSession = Depends(dependencies.db_session),
            r: redis.RedisClient = Depends(dependencies.redis),
        ) -> "SampleEditWorkflow":
            if project_id is not None and seq_request_id is not None:
                raise exc.BadRequestException("Edit the samples of a project or of a request, not both.")
            # Same conditions as the entry points (project Manage menu, request Workflows tile)
            if project_id is not None:
                if session.get_access_level(Q.project.permissions(project_id, current_user.id)) < C.AccessLevel.WRITE:
                    if session.first(Q.project.select(id=project_id)) is None:
                        raise exc.NotFoundException("Project not found.")
                    raise exc.NoPermissionsException("Samples can only be edited while the project is a draft.")
            elif seq_request_id is not None:
                if session.get_access_level(Q.seq_request.permissions(seq_request_id, current_user.id)) < C.AccessLevel.READ:
                    if session.first(Q.seq_request.select(id=seq_request_id)) is None:
                        raise exc.NotFoundException("Seq request not found.")
                    raise exc.NoPermissionsException("You do not have permission to edit samples of this request.")
                if not sample_edit.count_editable(session, current_user.id, seq_request_id=seq_request_id):
                    raise exc.NoPermissionsException("There are no samples in this request that you can edit.")
            elif not current_user.is_insider:
                raise exc.NoPermissionsException("Edit samples from their project or request.")

            workflow = cls(
                step=step, user=current_user, project_id=project_id, seq_request_id=seq_request_id, r=r, uuid=uuid,
            )
            # The table step needs a run that went through selection (state expires / is cleared on completion)
            if step != wf.SelectSamplesForm.__name__ and step not in workflow.step_tracker.steps:
                raise exc.BadRequestException(EXPIRED)
            return workflow
        return dependency

    @classmethod
    def Begin(cls) -> RouteFunc:
        def route(
            form: wf.SelectSamplesForm = Depends(wf.SelectSamplesForm.Init()),
        ):
            return form.make_response()
        return route

    def get_next_step(self, form: "SampleEditWorkflowStep") -> "SampleEditWorkflowStep":
        self.add_step(form.__class__.__name__)
        match form.__class__:
            case wf.SelectSamplesForm:
                next_form = wf.SampleEditTableForm(workflow=self)
            case _:
                raise exc.OpeNGSyncServerException(f"Unknown form class {form.__class__.__name__} in SampleEditWorkflow.")

        self.previous_url = responses.url_for(
            f"{self.__class__.__name__}.{form.__class__.__name__}.Previous",
        ).include_query_params(uuid=self.uuid, **self._query_params)
        self.add_step(next_form.__class__.__name__)
        return next_form

    @classmethod
    def Router(cls) -> APIRouter:
        router = APIRouter(prefix="/sample-edit", tags=["sample-edit"], dependencies=[Depends(dependencies.require_user)])
        router.add_api_route("/begin", SampleEditWorkflow.Begin(), methods=["GET"], name="SampleEditWorkflow.Begin")
        router.include_router(wf.SelectSamplesForm.Router(cls.__name__))
        router.include_router(wf.SampleEditTableForm.Router(cls.__name__))
        return router
