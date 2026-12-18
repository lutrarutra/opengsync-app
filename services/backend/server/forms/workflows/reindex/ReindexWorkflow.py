from typing import Self

from fastapi import Query, Depends, APIRouter

from opengsync_db import models, queries as Q, SyncSession, categories as C

from ....core import dependencies, exceptions as exc, redis, responses
from ....utils import prep_table as prep_table_utils
from ..HTMXWorkflow import HTMXWorkflow, WorkflowFunc
from ..HTMXWorkflowStep import HTMXWorkflowStep
from ...HTMXForm import RouteFunc, FormFunc
from .. import reindex as wf

# Step metadata: library ids in the order of the lab prep's prep table (empty outside a lab prep or without one)
PREP_TABLE_LIBRARY_ORDER = "prep_table_library_order"


class ReindexWorkflowStep(HTMXWorkflowStep):
    workflow: "ReindexWorkflow"

    def __init__(self, workflow: "ReindexWorkflow") -> None:
        super().__init__(workflow=workflow)
        self.post_url = responses.url_for(f"{self.workflow.__class__.__name__}.{self.__class__.__name__}.Submit").include_query_params(uuid=self.workflow.uuid, **self.workflow._query_params)

    def prep_table_order_differs(self, *, atac: bool) -> bool:
        """Whether the prep table lists this step's libraries (ATAC or not) in another order than
        its spreadsheet, which has them by library id."""
        prep_order: list[int] = self.workflow.metadata.get(PREP_TABLE_LIBRARY_ORDER) or []
        if not prep_order:
            return False
        library_table = self.workflow.tables["library_table"]
        is_atac = library_table["library_type"] == C.LibraryType.TENX_SC_ATAC
        library_ids = sorted(int(library_id) for library_id in library_table.loc[is_atac if atac else ~is_atac, "library_id"])
        return prep_table_utils.order_differs(prep_order, library_ids)

    @classmethod
    def Init(cls: type[Self]) -> FormFunc:
        def dependency(
            workflow: ReindexWorkflow = Depends(ReindexWorkflow.Init(cls.__name__))
        ) -> Self:
            return cls(workflow=workflow)
        return dependency

    @classmethod
    def Validate(cls: type[Self]) -> FormFunc:
        def dependency(
            form: Self = Depends(super(ReindexWorkflowStep, cls).Validate()),
        ) -> Self:
            return form
        return dependency


class ReindexWorkflow(HTMXWorkflow):
    def __init__(self, step: str, r: redis.RedisClient, uuid: str | None = None) -> None:
        super().__init__(uuid=uuid, r=r, step=step)
        self.seq_request_id: int | None = None
        self.lab_prep_id: int | None = None
        self.pool_id: int | None = None
        self._query_params: dict = {}

    @classmethod
    def Init(cls, step: str) -> WorkflowFunc:
        def dependency(
            seq_request_id: int | None = Query(None, description="Seq Request ID to filter libraries by"),
            lab_prep_id: int | None = Query(None, description="Lab Prep ID to filter libraries by"),
            pool_id: int | None = Query(None, description="Pool ID to filter libraries by"),
            uuid: str | None = Query(None, description="The UUID of the workflow state."),
            current_user: models.User = Depends(dependencies.require_user),
            session: SyncSession = Depends(dependencies.db_session),
            r: redis.RedisClient = Depends(dependencies.redis),
        ) -> "ReindexWorkflow":
            if seq_request_id is not None:
                if session.first(Q.seq_request.select(id=seq_request_id)) is None:
                    raise exc.NotFoundException()
                if session.get_access_level(Q.seq_request.permissions(seq_request_id, current_user.id)) < C.AccessLevel.WRITE:
                    raise exc.NoPermissionsException("You do not have permission to edit this seq request.")
            if lab_prep_id is not None:
                if session.first(Q.lab_prep.select(id=lab_prep_id)) is None:
                    raise exc.NotFoundException()
                if not current_user.is_insider:
                    raise exc.NoPermissionsException("You do not have permission to access this lab prep.")
            if pool_id is not None:
                if session.first(Q.pool.select(id=pool_id)) is None:
                    raise exc.NotFoundException()
                if session.get_access_level(Q.pool.permissions(pool_id, current_user.id)) < C.AccessLevel.WRITE:
                    raise exc.NoPermissionsException("You do not have permission to edit this pool.")
            if seq_request_id is None and not current_user.is_insider:
                raise exc.NoPermissionsException()

            workflow = cls(uuid=uuid, r=r, step=step)
            workflow.seq_request_id = seq_request_id
            workflow.lab_prep_id = lab_prep_id
            workflow.pool_id = pool_id
            # The state is keyed by UUID only: later steps need a run that reached them and
            # that was started for the same context (access was checked for this context only)
            if step != wf.SelectSamplesForm.__name__:
                if step not in workflow.step_tracker.steps:
                    raise exc.BadRequestException("This reindexing has expired. Please start again.")
                if workflow.bound_context() != workflow.context():
                    raise exc.BadRequestException("This reindexing belongs to another context.")
            workflow._query_params = {}
            if seq_request_id is not None:
                workflow._query_params["seq_request_id"] = seq_request_id
            if lab_prep_id is not None:
                workflow._query_params["lab_prep_id"] = lab_prep_id
            if pool_id is not None:
                workflow._query_params["pool_id"] = pool_id
            return workflow
        return dependency

    def context(self) -> dict[str, int | None]:
        return {"seq_request_id": self.seq_request_id, "lab_prep_id": self.lab_prep_id, "pool_id": self.pool_id}

    def bound_context(self) -> dict[str, int | None]:
        return {key: self.header.get(key) for key in ("seq_request_id", "lab_prep_id", "pool_id")}

    def bind_context(self) -> None:
        for key, value in self.context().items():
            self.header[key] = value

    @classmethod
    def Begin(cls) -> RouteFunc:
        def route(
            form: wf.SelectSamplesForm = Depends(wf.SelectSamplesForm.Init()),
            session: SyncSession = Depends(dependencies.db_session),
        ):
            if form.workflow.lab_prep_id is not None:
                # The checklist's 'Index Libraries' step: start with the prep's libraries that have no index yet
                form.selected_library_ids.data = sorted(
                    library.id for library in session.get_all(
                        Q.library.select(lab_prep_id=form.workflow.lab_prep_id, indexed=False), limit=None,
                    )
                )
            return form.make_response()
        return route

    def get_next_step(self, form: "ReindexWorkflowStep") -> "ReindexWorkflowStep":
        """Advance to the next reindex step and remember how to go back."""
        self.add_step(form.__class__.__name__)

        match form.__class__:
            case wf.SelectSamplesForm:
                if wf.BarcodeInputForm.is_applicable(form.workflow):
                    next_step_class = wf.BarcodeInputForm
                elif wf.TENXATACBarcodeInputForm.is_applicable(form.workflow):
                    next_step_class = wf.TENXATACBarcodeInputForm
                elif wf.BarcodeMatchForm.is_applicable(form.workflow):
                    next_step_class = wf.BarcodeMatchForm
                else:
                    next_step_class = wf.CompleteReindexForm
            case wf.BarcodeInputForm:
                if wf.TENXATACBarcodeInputForm.is_applicable(form.workflow):
                    next_step_class = wf.TENXATACBarcodeInputForm
                elif wf.BarcodeMatchForm.is_applicable(form.workflow):
                    next_step_class = wf.BarcodeMatchForm
                else:
                    next_step_class = wf.CompleteReindexForm
            case wf.TENXATACBarcodeInputForm:
                if wf.BarcodeMatchForm.is_applicable(form.workflow):
                    next_step_class = wf.BarcodeMatchForm
                else:
                    next_step_class = wf.CompleteReindexForm
            case wf.BarcodeMatchForm:
                next_step_class = wf.CompleteReindexForm
            case _:
                raise exc.OpeNGSyncServerException(
                    f"Unknown form class {form.__class__.__name__} in ReindexWorkflow."
                )

        next_step = next_step_class(workflow=self)
        # Store the back URL on the destination step.  Storing it before
        # constructing the destination overwrites the current step's own back
        # URL when the user navigates forward again after going back.
        self.previous_url = responses.url_for(
            f"{self.__class__.__name__}.{form.__class__.__name__}.Previous",
        ).include_query_params(uuid=self.uuid, **self._query_params)
        self.add_step(next_step.__class__.__name__)
        return next_step

    @classmethod
    def Router(cls) -> APIRouter:
        router = APIRouter(prefix="/reindex", tags=["reindex"])
        router.add_api_route("/begin", ReindexWorkflow.Begin(), methods=["GET"], name="ReindexWorkflow.Begin")
        router.include_router(wf.SelectSamplesForm.Router(cls.__name__))
        router.include_router(wf.BarcodeInputForm.Router(cls.__name__))
        router.include_router(wf.TENXATACBarcodeInputForm.Router(cls.__name__))
        router.include_router(wf.BarcodeMatchForm.Router(cls.__name__))
        router.include_router(wf.CompleteReindexForm.Router(cls.__name__))
        return router