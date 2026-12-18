"""Edit Sample Links: insiders add, remove and re-annotate the samples of libraries.

Steps: select libraries → link table (library + sample) → new samples (project, organism) → their attributes →
one multiplexing step per mux type in the new layout → confirm. Nothing is written before the confirmation.

Workflow tables (kept per step in Redis):

- ``library_table``: the selected libraries, one row each (library_id, library_name, sample_pool, mux_type_id, ...)
- ``original_links``: their links when they were selected, with the mux values (MUX_COLUMNS)
- ``link_table``: the new layout, one row per link. ``sample_id`` is empty for new samples, which are identified by
  their name. ``sample_key`` identifies a sample ("id:<id>" or "new:<name>") and ``sample_label`` names it uniquely.
- ``new_sample_table``: one row per new sample name (project_id, organism_id/organism_name, ``_attr_*`` attributes).
  ``sample_id`` is set when the name is a sample of the chosen project already, which is then linked instead.
"""
from typing import Self, Sequence

import pandas as pd
from fastapi import Query, Depends, APIRouter
from fastapi.responses import Response

from opengsync_db import models, queries as Q, SyncSession, categories as C

from ....core import dependencies, exceptions as exc, redis, responses, query_options
from ..HTMXWorkflow import HTMXWorkflow, WorkflowFunc
from ..HTMXWorkflowStep import HTMXWorkflowStep
from ...HTMXForm import RouteFunc, FormFunc
from .. import sample_links as wf

EXPIRED = "This sample link edit has expired. Please start again."

# The keys of the link muxes, prefixed: 'ocm_barcode' is the on-chip channel of hashtags (TENX_OCM_ABC_HASH)
MUX_COLUMNS = ["mux_barcode", "mux_pattern", "mux_read", "mux_ocm_barcode"]
LIBRARY_COLUMNS = ["library_name", "sample_pool", "library_type_id", "service_type_id", "mux_type_id", "status_id", "seq_request_id"]


class SampleLinksWorkflowStep(HTMXWorkflowStep):
    workflow: "SampleLinksWorkflow"

    @property
    def post_url(self) -> responses.URL:
        return self.PostURL(
            prefix="SampleLinksWorkflow",
        ).include_query_params(uuid=self.workflow.uuid, **self.workflow._query_params)

    @classmethod
    def Init(cls: type[Self]) -> FormFunc:
        def dependency(
            workflow: SampleLinksWorkflow = Depends(SampleLinksWorkflow.Init(cls.__name__)),
        ) -> Self:
            return cls(workflow=workflow)
        return dependency

    @classmethod
    def Validate(cls: type[Self]) -> FormFunc:
        def dependency(
            form: Self = Depends(super(SampleLinksWorkflowStep, cls).Validate()),
        ) -> Self:
            return form
        return dependency


class SampleLinksWorkflow(HTMXWorkflow):
    def __init__(
        self,
        step: str,
        seq_request_id: int | None,
        lab_prep_id: int | None,
        r: redis.RedisClient,
        uuid: str | None = None,
    ) -> None:
        super().__init__(uuid=uuid, r=r, step=step)
        self.seq_request_id = seq_request_id
        self.lab_prep_id = lab_prep_id
        self._query_params: dict = {}
        if seq_request_id is not None:
            self._query_params["seq_request_id"] = seq_request_id
        if lab_prep_id is not None:
            self._query_params["lab_prep_id"] = lab_prep_id

    @classmethod
    def Init(cls, step: str) -> WorkflowFunc:
        def dependency(
            seq_request_id: int | None = Query(None, description="Seq Request ID to filter libraries by"),
            lab_prep_id: int | None = Query(None, description="Lab Prep ID to filter libraries by"),
            uuid: str | None = Query(None, description="The UUID of the workflow state."),
            session: SyncSession = Depends(dependencies.db_session),
            r: redis.RedisClient = Depends(dependencies.redis),
        ) -> "SampleLinksWorkflow":
            if seq_request_id is not None and session.first(Q.seq_request.select(id=seq_request_id)) is None:
                raise exc.NotFoundException("Seq request not found.")
            if lab_prep_id is not None and session.first(Q.lab_prep.select(id=lab_prep_id)) is None:
                raise exc.NotFoundException("Lab prep not found.")
            workflow = cls(step=step, seq_request_id=seq_request_id, lab_prep_id=lab_prep_id, r=r, uuid=uuid)
            # Every step after the selection needs a run that went through it (state expires / is cleared on completion)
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

    @classmethod
    def QueryLibraries(cls) -> RouteFunc:
        def route(
            uuid: str = Query(..., description="The UUID of the workflow state."),
            word: str | None = Query(None, description="Search word for library or sample pool name"),
            page: int = Query(0, ge=0, description="Page number, starting from 0"),
            session: SyncSession = Depends(dependencies.db_session),
            r: redis.RedisClient = Depends(dependencies.redis),
        ) -> Response:
            """Options for the Library column: only the libraries selected in the first step."""
            workflow = cls(step=wf.SelectLibrariesForm.__name__, seq_request_id=None, lab_prep_id=None, r=r, uuid=uuid)
            if (library_table := workflow.tables.get("library_table")) is None:
                raise exc.BadRequestException(EXPIRED)
            return query_options.options_response(
                session, Q.library.select(ids=[int(i) for i in library_table["library_id"]]),
                columns=query_options.LIBRARY_SEARCH_COLUMNS, word=word, page=page,
                order_column=models.Library.name, label=lambda library: library.name,
            )
        return route

    # ── Tables ─────────────────────────────────────────────────────────

    def link_rows(self) -> pd.DataFrame:
        """``link_table`` with the columns of each row's library, in the same order and index."""
        link_table = self.tables["link_table"].reset_index(drop=True)
        library_table = self.tables["library_table"]
        rows = link_table.merge(library_table[["library_id", *LIBRARY_COLUMNS]], on="library_id", how="left")
        rows.index = link_table.index
        return rows

    def mux_rows(self, mux_types: Sequence[C.MUXType]) -> pd.DataFrame:
        """The rows of ``link_rows`` whose library is multiplexed with one of ``mux_types``."""
        rows = self.link_rows()
        return rows[rows["mux_type_id"].isin([mux_type.id for mux_type in mux_types])]

    def has_new_samples(self) -> bool:
        return bool(self.tables["link_table"]["sample_id"].isna().any())

    def has_unknown_samples(self) -> bool:
        """New sample names that are not samples of their project yet: they need attributes."""
        new_sample_table = self.tables.get("new_sample_table")
        return new_sample_table is not None and bool(new_sample_table["sample_id"].isna().any())

    # ── Navigation ─────────────────────────────────────────────────────

    def _mux_or_confirm(self, after: type[SampleLinksWorkflowStep] | None = None) -> SampleLinksWorkflowStep:
        """The next multiplexing step needed by the layout, the confirmation when there is none."""
        steps: list = [wf.OCMMuxForm, wf.OligoMuxForm, wf.FlexMuxForm, wf.ParseMuxForm]
        for step in steps[steps.index(after) + 1 if after is not None else 0:]:
            if step.is_applicable(self):
                return step(workflow=self)
        return wf.ConfirmForm(workflow=self)

    def get_next_step(self, form: SampleLinksWorkflowStep) -> SampleLinksWorkflowStep:
        self.add_step(form.__class__.__name__)
        next_form: SampleLinksWorkflowStep
        match form.__class__:
            case wf.SelectLibrariesForm:
                next_form = wf.LinkTableForm(workflow=self)
            case wf.LinkTableForm:
                next_form = wf.NewSamplesForm(workflow=self) if self.has_new_samples() else self._mux_or_confirm()
            case wf.NewSamplesForm:
                next_form = wf.AttributesForm(workflow=self) if self.has_unknown_samples() else self._mux_or_confirm()
            case wf.AttributesForm:
                next_form = self._mux_or_confirm()
            case wf.OCMMuxForm | wf.OligoMuxForm | wf.FlexMuxForm | wf.ParseMuxForm:
                next_form = self._mux_or_confirm(after=form.__class__)
            case _:
                raise exc.OpeNGSyncServerException(f"Unknown form class {form.__class__.__name__} in SampleLinksWorkflow.")

        self.previous_url = responses.url_for(
            f"{self.__class__.__name__}.{form.__class__.__name__}.Previous",
        ).include_query_params(uuid=self.uuid, **self._query_params)
        self.add_step(next_form.__class__.__name__)
        return next_form

    def complete_response(self, message: str) -> Response:
        if self.seq_request_id is not None:
            next_url = responses.url_for("seq_request_page", seq_request_id=self.seq_request_id)
        elif self.lab_prep_id is not None:
            next_url = responses.url_for("lab_prep_page", lab_prep_id=self.lab_prep_id)
        else:
            next_url = responses.url_for("libraries_page")
        self.complete()
        return responses.htmx_response(redirect=next_url, flash=responses.flash(message, "success"))

    @classmethod
    def Router(cls) -> APIRouter:
        router = APIRouter(prefix="/sample-links", tags=["sample-links"], dependencies=[Depends(dependencies.require_insider)])
        router.add_api_route("/begin", cls.Begin(), methods=["GET"], name="SampleLinksWorkflow.Begin")
        router.add_api_route("/libraries/query", cls.QueryLibraries(), methods=["GET"], name="SampleLinksWorkflow.query_libraries")
        for step in (
            wf.SelectLibrariesForm, wf.LinkTableForm, wf.NewSamplesForm, wf.AttributesForm,
            wf.OCMMuxForm, wf.OligoMuxForm, wf.FlexMuxForm, wf.ParseMuxForm, wf.ConfirmForm,
        ):
            router.include_router(step.Router(cls.__name__))
        return router
