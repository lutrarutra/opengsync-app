"""Cancel Libraries: reject, fail or archive several libraries at once.

Steps: select libraries -> status and comment -> review of everything that changes, saved on confirmation.

Contexts: a sequencing request, or none. Insiders only; sequenced libraries are admin-only. The status rules are in
``actions.cancel_libraries`` and ``transitions.settle``.
"""
from typing import Self

from fastapi import Query, Depends, APIRouter

from opengsync_db import models, queries as Q, SyncSession

from ....core import dependencies, exceptions as exc, redis, responses
from ..HTMXWorkflow import HTMXWorkflow, WorkflowFunc
from ..HTMXWorkflowStep import HTMXWorkflowStep
from ...HTMXForm import HTMXForm, RouteFunc, FormFunc
from ...common.library_edit import SEQUENCED_ADMIN_ONLY, not_editable
from .. import library_cancel as wf

EXPIRED = "This library cancellation has expired. Please start again."


class LibraryCancelWorkflowStep(HTMXWorkflowStep):
    workflow: "LibraryCancelWorkflow"

    @property
    def post_url(self) -> responses.URL:
        return self.PostURL(
            prefix="LibraryCancelWorkflow",
        ).include_query_params(uuid=self.workflow.uuid, **self.workflow._query_params)

    @classmethod
    def Init(cls: type[Self]) -> FormFunc:
        def dependency(
            workflow: LibraryCancelWorkflow = Depends(LibraryCancelWorkflow.Init(cls.__name__)),
        ) -> Self:
            return cls(workflow=workflow)
        return dependency

    @classmethod
    def Validate(cls: type[Self]) -> FormFunc:
        def dependency(
            form: Self = Depends(super(LibraryCancelWorkflowStep, cls).Validate()),
        ) -> Self:
            return form
        return dependency


class LibraryCancelWorkflow(HTMXWorkflow):
    def __init__(
        self,
        step: str,
        seq_request_id: int | None,
        r: redis.RedisClient,
        uuid: str | None = None,
    ) -> None:
        super().__init__(uuid=uuid, r=r, step=step)
        self.seq_request_id = seq_request_id
        self._query_params: dict = {}
        if seq_request_id is not None:
            self._query_params["seq_request_id"] = seq_request_id

    @property
    def next_url(self) -> responses.URL:
        if self.seq_request_id is not None:
            return responses.url_for("seq_request_page", seq_request_id=self.seq_request_id)
        return responses.url_for("dashboard")

    def check_libraries(self, session: SyncSession, form: HTMXForm, user_id: int, libraries: list[models.Library]) -> None:
        """The libraries must belong to the request and be editable by the user (sequenced ones: admins only)."""
        if self.seq_request_id is not None and any(library.seq_request_id != self.seq_request_id for library in libraries):
            form.add_general_error("Selected libraries do not belong to this request.")
            raise exc.FormValidationException(form)
        if locked := not_editable(session, user_id, [library.id for library in libraries]):
            form.add_general_error(f"{SEQUENCED_ADMIN_ONLY} {', '.join(locked)}")
            raise exc.FormValidationException(form)

    @classmethod
    def Init(cls, step: str) -> WorkflowFunc:
        def dependency(
            seq_request_id: int | None = Query(None, description="Seq Request ID to filter libraries by"),
            uuid: str | None = Query(None, description="The UUID of the workflow state."),
            session: SyncSession = Depends(dependencies.db_session),
            r: redis.RedisClient = Depends(dependencies.redis),
        ) -> "LibraryCancelWorkflow":
            if seq_request_id is not None and session.first(Q.seq_request.select(id=seq_request_id)) is None:
                raise exc.NotFoundException("Seq request not found.")
            workflow = cls(
                step=step,
                seq_request_id=seq_request_id,
                r=r,
                uuid=uuid,
            )
            # The later steps need a run that went through selection (state expires / is cleared on completion)
            if step != wf.SelectLibrariesForm.__name__ and step not in workflow.step_tracker.steps:
                raise exc.BadRequestException(EXPIRED)
            return workflow
        return dependency

    @classmethod
    def Begin(cls) -> RouteFunc:
        def route(
            form: wf.SelectLibrariesForm = Depends(wf.SelectLibrariesForm.Init()),
        ):
            return form.make_response()
        return route

    def get_next_step(self, form: "LibraryCancelWorkflowStep") -> "LibraryCancelWorkflowStep":
        self.add_step(form.__class__.__name__)
        match form.__class__:
            case wf.SelectLibrariesForm:
                next_form = wf.CancelStatusForm(workflow=self)
            case wf.CancelStatusForm:
                next_form = wf.ConfirmForm(workflow=self)
            case _:
                raise exc.OpeNGSyncServerException(f"Unknown form class {form.__class__.__name__} in LibraryCancelWorkflow.")

        self.previous_url = responses.url_for(
            f"{self.__class__.__name__}.{form.__class__.__name__}.Previous",
        ).include_query_params(uuid=self.uuid, **self._query_params)
        self.add_step(next_form.__class__.__name__)
        return next_form

    @classmethod
    def Router(cls) -> APIRouter:
        router = APIRouter(prefix="/library-cancel", tags=["library-cancel"], dependencies=[Depends(dependencies.require_insider)])
        router.add_api_route("/begin", LibraryCancelWorkflow.Begin(), methods=["GET"], name="LibraryCancelWorkflow.Begin")
        router.include_router(wf.SelectLibrariesForm.Router(cls.__name__))
        router.include_router(wf.CancelStatusForm.Router(cls.__name__))
        router.include_router(wf.ConfirmForm.Router(cls.__name__))
        return router
