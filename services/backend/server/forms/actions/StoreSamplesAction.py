from collections.abc import Sequence
from datetime import datetime, timezone

from fastapi import Depends, Response, Query
from loguru import logger

from opengsync_db import categories as C, SyncSession, queries as Q, models
from opengsync_db.transitions import run_operation, receipt as receipt_ops

from ...core import dependencies, exceptions, responses
from ...components import inputs
from ..HTMXForm import RouteFunc, FormFunc, htmx_route, HTMXForm


def store_items(
    session: SyncSession,
    samples: Sequence[models.Sample] = (),
    libraries: Sequence[models.Library] = (),
    pools: Sequence[models.Pool] = (),
    subject: models.SeqRequest | None = None,
) -> None:
    """Mark samples, libraries and pools as received and stored, and move their requests on once everything
    of theirs is stored. Used by this action and by the planning board's "Mark stored"."""
    with run_operation(session, receipt_ops.STORE_SAMPLES, subject=subject):
        check_request_ids: set[int] = set()
        for sample in samples:
            sample.status = C.SampleStatus.STORED
            sample.timestamp_stored_utc = datetime.now(timezone.utc)
            for library_link in sample.library_links:
                if library_link.library.seq_request.status == C.SeqRequestStatus.ACCEPTED:
                    check_request_ids.add(library_link.library.seq_request.id)
            session.save(sample)

        for library in libraries:
            if library.seq_request_id not in check_request_ids:
                check_request_ids.add(library.seq_request_id)

            if library.seq_request.submission_type == C.SubmissionType.QC_ONLY:
                # A library already in a QC prep keeps its QC status
                if library.status < C.LibraryStatus.STORED:
                    library.status = C.LibraryStatus.STORED
            elif library.is_pooled:
                library.status = C.LibraryStatus.POOLED
            else:
                library.status = C.LibraryStatus.STORED

            library.timestamp_stored_utc = datetime.now(timezone.utc)
            session.save(library)

        for pool in pools:
            if pool.seq_request_id is not None:
                check_request_ids.add(pool.seq_request_id)

            pool.status = C.PoolStatus.STORED
            pool.timestamp_stored_utc = datetime.now(timezone.utc)
            session.save(pool)

        for _srid in check_request_ids:
            seq_request = session.get_one(Q.seq_request.select(id=_srid))

            if seq_request.submission_type == C.SubmissionType.QC_ONLY:
                # Libraries become QC_PENDING only when they are added to a QC prep
                all_libraries_stored = all(
                    library.status >= C.LibraryStatus.STORED
                    for library in seq_request.libraries
                )
                # Not when the request moved on already (e.g. finished by a QC prep before receipt)
                if all_libraries_stored and seq_request.libraries and seq_request.status == C.SeqRequestStatus.ACCEPTED:
                    seq_request.status = C.SeqRequestStatus.SAMPLES_RECEIVED
                    session.save(seq_request)

            elif seq_request.submission_type == C.SubmissionType.RAW_SAMPLES:
                all_samples_stored = True
                for sample in seq_request.samples:
                    all_samples_stored = sample.status >= C.SampleStatus.STORED and all_samples_stored
                    if not all_samples_stored:
                        break
                if all_samples_stored:
                    seq_request.status = C.SeqRequestStatus.SAMPLES_RECEIVED
                    session.save(seq_request)

            elif seq_request.submission_type == C.SubmissionType.POOLED_LIBRARIES:
                all_pools_stored = True
                for pool in seq_request.pools:
                    all_pools_stored = pool.status >= C.PoolStatus.STORED and all_pools_stored
                    if not all_pools_stored:
                        logger.info(f"Pool {pool.id} status: {pool.status} not stored")
                        break
                if all_pools_stored:
                    seq_request.status = C.SeqRequestStatus.PREPARED
                    session.save(seq_request)

            elif seq_request.submission_type == C.SubmissionType.UNPOOLED_LIBRARIES:
                all_libraries_stored = True
                for library in seq_request.libraries:
                    all_libraries_stored = library.status >= C.LibraryStatus.STORED and all_libraries_stored
                    if not all_libraries_stored:
                        break
                if all_libraries_stored:
                    seq_request.status = C.SeqRequestStatus.SAMPLES_RECEIVED
                    session.save(seq_request)


class StoreSamplesAction(HTMXForm):
    template_path = "actions/store-samples.html"
    selected_sample_ids = inputs.tables.SampleSelectTableField(
        "Samples",
        "store-samples",
        status_in=[C.SampleStatus.WAITING_DELIVERY],
        select_all=True,
        required=False
    )
    selected_library_ids = inputs.tables.LibrarySelectTableField(
        "Libraries",
        "store-samples",
        status_in=[C.LibraryStatus.ACCEPTED],
        select_all=True,
        required=False
    )
    selected_pool_ids = inputs.tables.PoolSelectTableField(
        "Pools",
        "store-samples",
        status_in=[C.PoolStatus.ACCEPTED],
        select_all=True,
        required=False
    )

    def __init__(self, seq_request_id: int | None = None) -> None:
        super().__init__()
        self.seq_request_id = seq_request_id
        self.post_url = responses.url_for(f"{self.__class__.__name__}.Submit")
        if seq_request_id is not None:
            # As in legacy: every table is limited to the request, and submitting returns to it.
            for field in (self.selected_sample_ids, self.selected_library_ids, self.selected_pool_ids):
                field.query_params["seq_request_id"] = seq_request_id
            self.post_url = self.post_url.include_query_params(seq_request_id=seq_request_id)

    @classmethod
    def Init(cls) -> FormFunc:
        def dependency(seq_request_id: int | None = Query(None)) -> "StoreSamplesAction":
            form = cls(seq_request_id=seq_request_id)
            return form
        return dependency

    @htmx_route("GET")
    def Begin(cls) -> RouteFunc:
        def route(
            form: "StoreSamplesAction" = Depends(StoreSamplesAction.Init()),
            session: SyncSession = Depends(dependencies.db_session),
            _=Depends(dependencies.require_insider),
        ):
            if form.seq_request_id is not None:
                seq_request = session.get_one(Q.seq_request.select(id=form.seq_request_id))
                # Pre-select everything from the request that is still waiting to be delivered.
                if seq_request.submission_type == C.SubmissionType.RAW_SAMPLES:
                    form.selected_sample_ids.data = [
                        sample.id for sample in session.get_all(Q.sample.select(
                            seq_request_id=form.seq_request_id, status=C.SampleStatus.WAITING_DELIVERY
                        ), limit=None)
                    ]
                elif seq_request.submission_type in (C.SubmissionType.UNPOOLED_LIBRARIES, C.SubmissionType.QC_ONLY):
                    form.selected_library_ids.data = [
                        library.id for library in session.get_all(Q.library.select(
                            seq_request_id=form.seq_request_id, status=C.LibraryStatus.ACCEPTED
                        ), limit=None)
                    ]
                elif seq_request.submission_type == C.SubmissionType.POOLED_LIBRARIES:
                    form.selected_pool_ids.data = [
                        pool.id for pool in session.get_all(Q.pool.select(
                            seq_request_id=form.seq_request_id, status=C.PoolStatus.ACCEPTED
                        ), limit=None)
                    ]
            return form.make_response()
        return route

    @htmx_route("POST")
    def Submit(cls) -> RouteFunc:
        def route(
            _=Depends(dependencies.require_insider),
            form: "StoreSamplesAction" = Depends(StoreSamplesAction.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            seq_request = None
            if form.seq_request_id is not None:
                seq_request = session.get_one(Q.seq_request.select(id=form.seq_request_id))

            if not (form.selected_sample_ids.data or form.selected_library_ids.data or form.selected_pool_ids.data):
                form.add_general_error("Select at least one sample, library, or pool.")
                raise exceptions.FormValidationException(form)

            store_items(
                session,
                samples=form.selected_sample_ids.get_selected_samples(session=session),
                libraries=form.selected_library_ids.get_selected_libraries(session=session),
                pools=form.selected_pool_ids.get_selected_pools(session=session),
                subject=seq_request,
            )

            flash = responses.flash("Samples Stored!", "success")
            if form.seq_request_id is not None:
                return responses.htmx_response(redirect=responses.url_for("seq_request_page", seq_request_id=form.seq_request_id), flash=flash)
            
            return responses.htmx_response(redirect=responses.url_for("dashboard"), flash=flash)
        return route