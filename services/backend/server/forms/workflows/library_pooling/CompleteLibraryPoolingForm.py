from fastapi import Depends, Response
import sqlalchemy as sa
from sqlalchemy import orm
import pandas as pd
from pydantic import BaseModel

from opengsync_db import models, queries as Q, SyncSession, categories as C, actions
from opengsync_db.transitions import run_operation, lab as lab_ops

from opengsync_db.core.blueprints import pd_transforms as T

from ....core import dependencies, exceptions as exc, responses
from ....core.context import ctx
from ....utils import parsing, barcodes
from ...HTMXForm import RouteFunc, htmx_route
from .LibraryPoolingWorkflow import LibraryPoolingWorkflow, LibraryPoolingWorkflowStep, NOT_A_POOL, pool_name


class PoolGroupKey(BaseModel):
    pool: str


class PooledLibraryRow(BaseModel):
    library_id: int


class CompleteLibraryPoolingForm(LibraryPoolingWorkflowStep):
    workflow: LibraryPoolingWorkflow
    template_path = "workflows/library_pooling/complete-pooling.html"

    def __init__(self, workflow: LibraryPoolingWorkflow) -> None:
        super().__init__(workflow=workflow)
        self.barcode_table = None
        self.lab_prep: models.LabPrep | None = None

    def prepare_context(self) -> None:
        session = ctx.session
        self.lab_prep = session.get_one(Q.lab_prep.select(id=self.workflow.lab_prep_id))
        pooling_table = self.workflow.tables["pooling_table"].copy()
        # one tab per pool: "1" and "{prep}_1" are the same pool
        pooling_table["pool"] = pooling_table["pool"].map(
            lambda value: value if str(value).strip().lower() in NOT_A_POOL else pool_name(self.lab_prep.name, value)  # type: ignore[union-attr]
        )
        barcode_table = T.lab_prep_barcodes(
            session.get_pandas(
                Q.pd.lab_prep_barcodes(self.workflow.lab_prep_id),
                limit=None,
            )
        )
        barcode_table["pool"] = parsing.map_columns(barcode_table, pooling_table, "library_id", "pool")
        self.barcode_table = barcodes.check_indices(barcode_table, groupby="pool")
        self._context["lab_prep"] = self.lab_prep

    @htmx_route("GET")
    def Previous(cls) -> RouteFunc:
        def route(
            form: CompleteLibraryPoolingForm = Depends(CompleteLibraryPoolingForm.Init()),
        ) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            current_user: models.User = Depends(dependencies.require_insider),
            form: CompleteLibraryPoolingForm = Depends(CompleteLibraryPoolingForm.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            lab_prep = session.get_one(
                Q.lab_prep.select(id=form.workflow.lab_prep_id).options(
                    orm.selectinload(models.LabPrep.pools).selectinload(models.Pool.experiment),
                )
            )
            pooling_table = form.workflow.tables["pooling_table"].copy()
            library_table = form.workflow.tables["library_table"]

            # rows name their pool in full ("1" and "{prep}_1" are one pool); x (failed), t (control), skip stay
            pooling_table["pool"] = pooling_table["pool"].map(
                lambda value: value if str(value).strip().lower() in NOT_A_POOL else pool_name(lab_prep.name, value)
            )

            # a pool may have been loaded on a flow cell since the spreadsheet was filled in
            locked = [pool for pool in lab_prep.pools if pool.is_locked]
            locked_library_ids = {
                library_id for (library_id,) in session.execute(
                    sa.select(models.Library.id).where(models.Library.pool_id.in_([pool.id for pool in locked]))
                )
            } if locked else set()
            if (
                pooling_table["library_id"].isin(locked_library_ids).any()
                or pooling_table["pool"].isin({pool.name for pool in locked}).any()
            ):
                raise exc.BadRequestException("A pool of this prep was loaded on a flow cell or sequenced in the meantime. Please start again.")

            # open pools are matched by name and kept (id, experiment, lanes, dilutions); only membership changes
            open_pools: dict[str, models.Pool] = {}
            for pool in lab_prep.pools:
                if not pool.is_locked:
                    open_pools.setdefault(pool.name, pool)
            unlocked = [pool for pool in lab_prep.pools if not pool.is_locked]

            with run_operation(session, lab_ops.POOL_LIBRARIES, subject=lab_prep):
                def _num_m_reads_requested(group: pd.DataFrame) -> float | None:
                    # per library in the pooling step; the pool requests the total
                    values = group["num_m_reads_requested"].dropna()
                    return float(values.sum()) if not values.empty else None

                for key, group in parsing.safe_groupby(pooling_table, PoolGroupKey):
                    pool_value = key.pool.strip().lower()
                    if pool_value == "t":
                        continue
                    libraries = [
                        session.get_one(Q.library.select(id=row.library_id))
                        for _, row in parsing.safe_iter(group, PooledLibraryRow)
                    ]
                    if pool_value in ("x", "skip"):
                        # x: failed; skip: not pooled (yet), back to PREPARING
                        for library in libraries:
                            if library.pool_id is not None:
                                actions.set_library_pool(session, library, None)
                            if pool_value == "x":
                                library.status = C.LibraryStatus.FAILED
                            elif library.status == C.LibraryStatus.POOLED:
                                library.status = C.LibraryStatus.PREPARING
                            session.save(library)
                        continue

                    name = key.pool
                    if (pool := open_pools.get(name)) is None:
                        pool = session.save(Q.pool.create(
                            name=name,
                            pool_type=C.PoolType.INTERNAL,
                            contact_email=current_user.email,
                            contact_name=current_user.name,
                            owner_id=current_user.id,
                            lab_prep_id=lab_prep.id,
                            num_m_reads_requested=_num_m_reads_requested(group),
                            clone_number=0,
                        ))
                        open_pools[name] = pool
                    else:
                        pool.num_m_reads_requested = _num_m_reads_requested(group)
                        session.save(pool)
                    for library in libraries:
                        actions.set_library_pool(session, library, pool)
                        library.status = C.LibraryStatus.POOLED
                        session.save(library)

                # open pools left without libraries go
                session.flush()
                for pool in unlocked:
                    if session.scalar(sa.select(sa.func.count(models.Library.id)).where(models.Library.pool_id == pool.id)) == 0:
                        session.delete(pool)

                for seq_request_id in library_table["seq_request_id"].dropna().unique():
                    seq_request = session.get_one(
                        Q.seq_request.select(id=int(seq_request_id)).options(
                            orm.selectinload(models.SeqRequest.libraries),
                        )
                    )
                    prepared = all(library.status.id >= C.LibraryStatus.POOLED.id for library in seq_request.libraries)
                    if prepared and seq_request.status == C.SeqRequestStatus.ACCEPTED:
                        seq_request.status = C.SeqRequestStatus.PREPARED
                        session.save(seq_request)

            form.workflow.complete()
            return responses.htmx_response(
                redirect=responses.url_for("lab_prep_page", lab_prep_id=form.workflow.lab_prep_id),
                flash=responses.flash("Library pooling completed!", "success"),
            )
        return route
