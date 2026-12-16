import os
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
import sqlalchemy as sa
from sqlalchemy import orm
import pandas as pd

from opengsync_db import (
    models,
    SyncSession,
    queries as Q,
    categories as C,
    actions,
)

from opengsync_db.core.blueprints import pd_transforms as T
from opengsync_db.transitions import run_operation, request as request_ops, create as create_ops

from ...core import dependencies, overview, responses, exceptions as exc, config, query_options, checklists
from ...utils.io import cells_as_text, neutralize_formulas
from ... import forms
from .data_browser import DataScope, data_browser_router
from ...components.tables import Table, TableState, Col, Field, Text, Exact, Enum, Entity, Variant, related

router = APIRouter(prefix="/seq_requests", tags=["seq_requests"])

R = models.SeqRequest
_FULL_NAME = Q.search.full_name(models.User)
_PROJECT_PATH = (R.libraries, models.Library.sample_links, models.links.SampleLibraryLink.sample, models.Sample.project)


class SeqRequestTable(Table):
    key = "req"
    model = models.SeqRequest
    noun = "requests"
    load = (
        orm.selectinload(R.assignees),
        orm.with_expression(R._library_types, R.library_types.expression),
        orm.with_expression(R._mux_types, R.mux_types.expression),
        orm.selectinload(R.requestor),
        orm.selectinload(R.group),
        orm.with_expression(R._num_libraries, R.num_libraries.expression),
    )
    columns = [
        Col("id", "ID", sort=True, search=Exact(R.id, prefixes=("BSR",)), hideable=False, size=1.5),
        Col(
            "name", "Name", sort=True, hideable=False, size=6,
            search=Text(R.name, Q.search.seq_request_identifier(R.id), compact=True),
        ),
        Col("library_types", "Library Types", size=3.5, filter=Enum(C.LibraryType, column=models.Library.type, via=R.libraries, short=True)),
        Col("status", "Status", sort=True, filter=Enum(C.SeqRequestStatus), size=3),
        Col("submission_type", "Submission", sort=True, filter=Enum(C.SubmissionType, short=True), size=2),
        Col(
            "group", "Group", size=3,
            sort=related(R.group, models.Group.name),
            search=Text(models.Group.name, via=R.group),
            filter=Entity(models.Group, via=R.group, option=query_options.group_option, search=(models.Group.name,)),
        ),
        Col(
            "requestor", "Requestor", size=3.5,
            sort=related(R.requestor, _FULL_NAME),
            search=Text(_FULL_NAME, models.User.email, via=R.requestor, weight=0.9),
            filter=Entity(models.User, via=R.requestor, option=query_options.user_option, search=(_FULL_NAME, models.User.email)),
        ),
        Col(
            "assignees", "Assignees", size=1, display=False, hideable=False, sort=R.num_assignees,
            search=Text(_FULL_NAME, models.User.email, via=R.assignees, weight=0.9),
            filter=Entity(
                models.User, via=R.assignees, option=query_options.user_option,
                search=(_FULL_NAME, models.User.email), from_rows=True,
            ),
        ),
        Col("num_samples", "# Samples", sort=True, size=1),
        Col("num_libraries", "# Libraries", sort=True, size=1),
        Col("timestamp_submitted", "Submitted", sort=R.timestamp_submitted_utc, size=2.5),
        Col("timestamp_completed", "Completed", sort=R.timestamp_finished_utc, size=2.5),
        Field(
            "project", "Project",
            search=Text(models.Project.title, models.Project.identifier, via=_PROJECT_PATH),
            filter=Entity(
                models.Project, via=_PROJECT_PATH, option=query_options.project_option,
                search=(models.Project.title, models.Project.identifier),
            ),
        ),
    ]
    variants = {
        "default": Variant(
            ["id", "name", "library_types", "status", "submission_type", "group", "requestor"],
            "components/tables/rows/seq_request.html", sizes={"id": 2.6}, dom_id="seq_request-table",
        ),
        "user": Variant(
            ["id", "name", "library_types", "status", "timestamp_submitted", "num_libraries"],
            "components/tables/rows/user-seq_request.html", dom_id="user-seq_request-table",
        ),
        "group": Variant(
            ["id", "name", "requestor", "status", "library_types", "submission_type", "timestamp_submitted", "num_libraries"],
            "components/tables/rows/group-seq_request.html", dom_id="group-seq_request-table",
        ),
        "project": Variant(
            ["id", "name", "status", "timestamp_submitted", "library_types", "num_libraries"],
            "components/tables/rows/project-seq_request.html", sizes={"id": 2.6}, dom_id="project-seq_request-table",
        ),
    }


@router.get("/render-table-page")
def render_seq_request_table(
    user_id: int | None = Query(None, description="Optional user ID to filter seq requests"),
    group_id: int | None = Query(None, description="Optional group ID to filter seq requests"),
    project_id: int | None = Query(None, description="Optional project ID to filter seq requests"),
    state: TableState = Depends(SeqRequestTable.params),
    current_user: models.User = Depends(dependencies.require_user),
    session: SyncSession = Depends(dependencies.db_session),
):
    stmt = Q.seq_request.select(requestor_id=user_id, group_id=group_id, project_id=project_id)
    table = SeqRequestTable(state, route="render_seq_request_table", user=current_user)

    if user_id is not None:
        if session.get_access_level(Q.user.permissions(user_id, current_user.id)) < C.AccessLevel.READ:
            raise exc.NoPermissionsException("You do not have permission to view seq requests for this user.")
        table.use("user", user_id=user_id)
        table.context["user_id"] = user_id
    elif group_id is not None:
        if session.get_access_level(Q.group.permissions(group_id, current_user.id)) < C.AccessLevel.READ:
            raise exc.NoPermissionsException("You do not have permission to view seq requests for this group.")
        table.use("group", group_id=group_id)
        table.context["group_id"] = group_id
    elif project_id is not None:
        if session.get_access_level(Q.project.permissions(project_id, current_user.id)) < C.AccessLevel.READ:
            raise exc.NoPermissionsException("You do not have permission to view seq requests for this project.")
        table.use("project", project_id=project_id, project=session.get_one(Q.project.select(id=project_id)))
    elif not current_user.is_insider:
        stmt = Q.seq_request.select(viewer_id=current_user.id, statement=stmt)

    return table.render(session, stmt)


@router.get("/search")
def search_seq_requests(
    word: str | None = Query(None, description="Search word for sequencing request name"),
    selected_id: int | None = Query(None, description="Currently selected sequencing request"),
    current_user: models.User = Depends(dependencies.require_user),
    page: int = Query(0, ge=0, description="Page number, starting from 0"),
    session: SyncSession = Depends(dependencies.db_session),
):
    stmt = Q.seq_request.select()

    if selected_id is not None and not word:
        stmt = Q.seq_request.select(id=selected_id, statement=stmt)
    elif word:
        stmt = Q.seq_request.search(name=word, statement=stmt)
    else:
        stmt = stmt.order_by(models.SeqRequest.name.asc())

    if not current_user.is_insider:
        stmt = Q.seq_request.select(viewer_id=current_user.id, statement=stmt)

    return query_options.search_response(session, stmt, page=page, option=query_options.seq_request_option)


@router.get("/render-feed")
def render_seq_request_feed(
    page: int = Query(0, ge=0, description="Page number, starting from 0"),
    current_user: models.User = Depends(dependencies.require_user),
    session: SyncSession = Depends(dependencies.db_session),
):
    PAGE_LIMIT = 10
    options = [
        orm.selectinload(models.SeqRequest.assignees),
        orm.selectinload(models.SeqRequest.requestor),
        orm.with_expression(
            models.SeqRequest._num_libraries, models.SeqRequest.num_libraries.expression
        ),
    ]
    if current_user.is_insider:
        stmt = Q.seq_request.select(
            status_in=[
                C.SeqRequestStatus.SUBMITTED,
                C.SeqRequestStatus.ACCEPTED,
                C.SeqRequestStatus.SAMPLES_RECEIVED,
                C.SeqRequestStatus.PREPARED,
                C.SeqRequestStatus.DATA_PROCESSING,
            ]
        ).order_by(
                models.SeqRequest.status,
            models.SeqRequest.timestamp_submitted_utc.desc(),
        )
    else:
        stmt = Q.seq_request.select(
            viewer_id=current_user.id,
        ).order_by(
            models.SeqRequest.timestamp_submitted_utc.desc(),
        )

    seq_requests, total = session.page(stmt, limit=PAGE_LIMIT, page=page, options=options)
    return responses.htmx_response(
        template="components/dashboard/seq_requests-feed.html",
        seq_requests=seq_requests,
        current_page=page,
        limit=PAGE_LIMIT,
        total=total,
    )

@router.delete("/{seq_request_id}/delete")
def delete_seq_request(
    seq_request_id: int,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
    user_id: int = Depends(dependencies.require_user_id),
):
    if access_level < C.AccessLevel.WRITE:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    if seq_request.status != C.SeqRequestStatus.DRAFT and access_level < C.AccessLevel.INSIDER:
        raise exc.NoPermissionsException("Only draft requests can be deleted by non-admins.")
    if not session.scalar(Q.seq_request.delete_permission(seq_request_id, user_id)):
        raise exc.NoPermissionsException("Only the requestor or a manager of the group can delete this request.")

    session.delete(seq_request)

    return responses.htmx_response(
        redirect=request.url_for("seq_requests_page"),
        flash=responses.flash(
            f"Deleted sequencing request '{seq_request.name}'", "success"
        ),
    )


@router.post("/{seq_request_id}/archive")
def archive_seq_request(
    seq_request_id: int,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    # DRAFT requests can be archived by users who can edit them, all others only by staff
    required = C.AccessLevel.WRITE if seq_request.status == C.SeqRequestStatus.DRAFT else C.AccessLevel.INSIDER
    if access_level < required:
        raise exc.NoPermissionsException()

    with run_operation(session, request_ops.ARCHIVE, subject=seq_request):
        seq_request.status = C.SeqRequestStatus.ARCHIVED
        session.save(seq_request)

    return responses.htmx_response(
        redirect=request.url_for("seq_request_page", seq_request_id=seq_request.id),
        flash=responses.flash(
            f"Archived sequencing request '{seq_request.name}'", "success"
        ),
    )


@router.post("/{seq_request_id}/unarchive")
def unarchive_seq_request(
    seq_request_id: int,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    current_user: models.User = Depends(dependencies.require_insider),
):
    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    with run_operation(session, request_ops.UNARCHIVE, subject=seq_request):
        seq_request.status = C.SeqRequestStatus.DRAFT
        seq_request.timestamp_submitted_utc = None
        session.save(seq_request)

    return responses.htmx_response(
        redirect=request.url_for("seq_request_page", seq_request_id=seq_request.id),
        flash=responses.flash(
            f"Unarchived sequencing request '{seq_request.name}'", "success"
        ),
    )


@router.get("/{seq_request_id}/export")
def export_seq_request(
    seq_request_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.READ:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    metadata = {
        "Name": [seq_request.name],
        "Description": [seq_request.description or ""],
        "Requestor": [seq_request.requestor.name],
        "Requestor Email": [seq_request.requestor.email],
        "Submission Type": [seq_request.submission_type.name],
        "Organization": [seq_request.organization_contact.name],
        "Organization Address": [seq_request.organization_contact.address or ""],
        "Contact Person": [seq_request.contact_person.name],
        "Contact Person Email": [seq_request.contact_person.email],
        "Contact Person Phone": [seq_request.contact_person.phone or ""],
    }

    if seq_request.group is not None:
        metadata["Group"] = [seq_request.group.name]
        metadata["Group ID"] = [seq_request.group.id]

    if seq_request.billing_code is not None:
        metadata["Billing Code"] = [seq_request.billing_code]

    metadata_df = pd.DataFrame.from_records(metadata).T

    libraries_df = T.seq_request_libraries(
        session.get_pandas(
            Q.pd.seq_request_libraries(seq_request_id, include_indices=True),
            limit=None,
        ),
        include_indices=True,
        collapse_indicies=False,
    )
    features_df = T.seq_request_features(
        session.get_pandas(Q.pd.seq_request_features(seq_request_id), limit=None)
    )

    bytes_io = BytesIO()
    with pd.ExcelWriter(bytes_io, engine="openpyxl") as writer:
        metadata_df.to_excel(writer, sheet_name="metadata", index=True)
        libraries_df.to_excel(writer, sheet_name="libraries", index=False)
        features_df.to_excel(writer, sheet_name="features", index=False)
        cells_as_text(writer.book)

    return responses.bytes_response(
        data=bytes_io, filename=f"request_{seq_request_id}.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.get("/{seq_request_id}/export-libraries")
def export_seq_request_libraries(
    seq_request_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.WRITE:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))
    libraries_df = T.seq_request_libraries(
        session.get_pandas(
            Q.pd.seq_request_libraries(seq_request_id, include_indices=True),
            limit=None,
        ),
        include_indices=True,
        collapse_indicies=False,
    )

    return Response(
        neutralize_formulas(libraries_df).to_csv(sep="\t", index=False).encode("utf-8"),
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=libraries_{seq_request.id}.tsv"
        },
    )


@router.post("/{seq_request_id}/clone", dependencies=[Depends(dependencies.seq_request_permissions)])
def clone_seq_request(
    seq_request_id: int,
    request: Request,
    method: Literal["pooled", "indexed", "raw"] = Query(...),
    session: SyncSession = Depends(dependencies.db_session),
):
    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))
    if seq_request.submission_type == C.SubmissionType.QC_ONLY:
        raise exc.BadRequestException("QC-only requests cannot be cloned.")
    cloned_request = actions.clone_seq_request(session=session, seq_request=seq_request, method=method)
    cloned_request.status = C.SeqRequestStatus.DRAFT
    return responses.htmx_response(
        redirect=request.url_for("seq_request_page", seq_request_id=cloned_request.id),
        flash=responses.flash("Request cloned", "success"),
    )


@router.delete("/{seq_request_id}/remove-all-libraries")
def remove_all_seq_request_libraries(
    seq_request_id: int,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.WRITE:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    if (
        seq_request.status != C.SeqRequestStatus.DRAFT
        and access_level < C.AccessLevel.INSIDER
    ):
        raise exc.NoPermissionsException()

    for library in seq_request.libraries:
        session.delete(library)

    return responses.htmx_response(
        redirect=request.url_for("seq_request_page", seq_request_id=seq_request_id),
        flash=responses.flash(
            f"Removed all libraries from sequencing request '{seq_request.name}'",
            "success",
        ),
    )


@router.get("/{seq_request_id}/overview", dependencies=[Depends(dependencies.seq_request_permissions)])
def render_seq_request_overview(
    seq_request_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    current_user: models.User = Depends(dependencies.require_user),
) -> dict:
    """Projects → samples → libraries → pools → experiments of the request (JSON for static/js/overview-graph.js)."""
    return overview.seq_request_graph(session, seq_request_id, insider=current_user.is_insider)

@router.delete("/{seq_request_id}/remove-assignee/{assignee_id}", dependencies=[Depends(dependencies.require_insider)])
def remove_seq_request_assignee(
    seq_request_id: int,
    assignee_id: int,
    session: SyncSession = Depends(dependencies.db_session),
):
    seq_request = session.get_one(
        Q.seq_request.select(id=seq_request_id),
        options=[orm.selectinload(models.SeqRequest.assignees)],
    )

    assignee = session.get_one(Q.user.select(id=assignee_id))

    if assignee not in seq_request.assignees:
        raise exc.BadRequestException()

    seq_request.assignees.remove(assignee)
    session.save(seq_request)

    return responses.htmx_response(flash=responses.flash("Assignee removed.", "success"))


def _submission_layout_options() -> list:
    """Load the submission layout with the samples, libraries and pools it places, and the requestor for the printout (for components/sample_submission_layout.html)."""
    layout = orm.selectinload(models.SeqRequest.submission_layout)
    return [
        orm.selectinload(models.SeqRequest.requestor),
        layout.selectinload(models.SampleSubmissionLayout.sample),
        layout.selectinload(models.SampleSubmissionLayout.library),
        layout.selectinload(models.SampleSubmissionLayout.pool),
    ]


@router.get("/{seq_request_id}/submit-checklist")
def get_seq_request_submit_checklist(
    seq_request_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
    _: models.User = Depends(dependencies.require_user),
):
    if access_level < C.AccessLevel.READ:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(
        Q.seq_request.select(id=seq_request_id).options(
            orm.selectinload(models.SeqRequest.seq_auth_form_file),
            orm.selectinload(models.SeqRequest.contact_person),
            orm.with_expression(
                models.SeqRequest._num_samples, models.SeqRequest.num_samples.expression
            ),
            orm.with_expression(
                models.SeqRequest._num_libraries,
                models.SeqRequest.num_libraries.expression,
            ),
            orm.with_expression(
                models.SeqRequest._library_types,
                models.SeqRequest.library_types.expression,
            ),
            orm.with_expression(
                models.SeqRequest._library_type_counts,
                models.SeqRequest.library_type_counts.expression,
            ),
            *_submission_layout_options(),
        )
    )
    checklist = seq_request.get_submit_checklist()

    return responses.htmx_response(
        template="components/checklists/seq_request-submit.html",
        seq_request=seq_request,
        submission_layout_status=seq_request.get_submission_layout_status(),
        **checklist,
    )


@router.get("/{seq_request_id}/review-checklist")
def get_seq_request_review_checklist(
    seq_request_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.INSIDER:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(
        Q.seq_request.select(id=seq_request_id),
        options=[
            orm.selectinload(models.SeqRequest.requestor),
            orm.selectinload(models.SeqRequest.contact_person),
            orm.selectinload(models.SeqRequest.organization_contact),
            orm.selectinload(models.SeqRequest.bioinformatician_contact),
            orm.selectinload(models.SeqRequest.billing_contact),
            orm.selectinload(models.SeqRequest.samples).selectinload(models.Sample.project),
            orm.selectinload(models.SeqRequest.samples).selectinload(models.Sample.organism),
            orm.selectinload(models.SeqRequest.samples).selectinload(models.Sample.library_links).selectinload(models.links.SampleLibraryLink.library),
            orm.selectinload(models.SeqRequest.libraries).selectinload(models.Library.pool),
            orm.selectinload(models.SeqRequest.libraries).selectinload(models.Library.indices),
            orm.selectinload(models.SeqRequest.sample_library_links).selectinload(models.links.SampleLibraryLink.library),
            orm.selectinload(models.SeqRequest.sample_library_links).selectinload(models.links.SampleLibraryLink.sample),
            orm.selectinload(models.SeqRequest.seq_auth_form_file),
            orm.selectinload(models.SeqRequest.delivery_email_links),
            orm.selectinload(models.SeqRequest.checklist_logs).selectinload(models.ChecklistLog.actor),
            *_submission_layout_options(),
        ],
    )

    checklist: dict = seq_request.get_review_checklist()
    contains_mux_samples = any(library.is_multiplexed for library in seq_request.libraries)

    return responses.htmx_response(
        template="components/checklists/seq_request-review.html",
        seq_request=seq_request,
        contains_mux_samples=contains_mux_samples,
        review_history=checklists.history(seq_request),
        submission_layout_status=seq_request.get_submission_layout_status(),
        **checklist,
    )


@router.post("/{seq_request_id}/review-check/{step}")
def check_seq_request_review_step(
    seq_request_id: int,
    step: str,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    current_user: models.User = Depends(dependencies.require_user),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.INSIDER:
        raise exc.NoPermissionsException()

    if step == "index_check":
        raise exc.BadRequestException("Index orientations are checked automatically once all indices are validated or from a kit.")
    if step == "check_barcodes":
        raise exc.BadRequestException("Barcodes are checked automatically once all indices are in forward orientation or from a kit.")
    if step == "check_protocols":
        raise exc.BadRequestException("Protocols are checked automatically once every library has a protocol with a read structure or its own read structure.")
    if step not in models.SeqRequest.MANUAL_REVIEW_STEPS:
        raise exc.BadRequestException(f"Unknown review step '{step}'.")

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    if step == "auth_form_checked":
        if seq_request.seq_auth_form_file is None:
            raise exc.BadRequestException("Sequencing authorization form not uploaded.")
        raw = str((request.state.form_data or {}).get("authorized_cost_cap") or "").strip().replace(",", ".")
        if not raw:
            raise exc.BadRequestException("Enter the authorized cost (0 if the form names none).")
        try:
            cost = Decimal(raw)
        except InvalidOperation:
            raise exc.BadRequestException(f"Authorized cost '{raw}' is not a number.")
        if not cost.is_finite() or cost < 0 or cost >= Decimal("1e10"):
            raise exc.BadRequestException("Authorized cost must be between 0 and 9,999,999,999.99.")
        seq_request.authorized_cost_cap = cost.quantize(Decimal("0.01"))
        session.save(seq_request)

    checklists.set_step(session, seq_request, step, checked=True, actor_id=current_user.id)

    return responses.htmx_response(
        redirect=request.url_for("seq_request_page", seq_request_id=seq_request.id).include_query_params(tab="request-review-tab"),
    )


@router.post("/{seq_request_id}/review-uncheck/{step}")
def uncheck_seq_request_review_step(
    seq_request_id: int,
    step: str,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    current_user: models.User = Depends(dependencies.require_user),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.INSIDER:
        raise exc.NoPermissionsException()

    if step == "check_barcodes":
        raise exc.BadRequestException("Barcodes are checked automatically once all indices are in forward orientation or from a kit.")
    if step == "check_protocols":
        raise exc.BadRequestException("Protocols are checked automatically once every library has a protocol with a read structure or its own read structure.")
    if step != "index_check" and step not in models.SeqRequest.MANUAL_REVIEW_STEPS:
        raise exc.BadRequestException(f"Unknown review step '{step}'.")

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    if step == "index_check":
        # The step is derived from the indices: orientations have to be validated again through the Index Check workflow
        if seq_request.all_indices_validated():
            checklists.log_step(session, seq_request, step, checked=False, actor_id=current_user.id)
        for index in session.execute(
            sa.select(models.LibraryIndex).join(models.LibraryIndex.library).where(models.Library.seq_request_id == seq_request.id)
        ).scalars():
            index.orientation = C.BarcodeOrientation.FORWARD_NOT_VALIDATED
    else:
        checklists.set_step(session, seq_request, step, checked=False, actor_id=current_user.id)

    return responses.htmx_response(
        redirect=request.url_for("seq_request_page", seq_request_id=seq_request.id).include_query_params(tab="request-review-tab"),
    )


@router.get("/{seq_request_id}/sample-table")
def get_seq_request_sample_table(
    seq_request_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
    _: models.User = Depends(dependencies.require_user),
):
    if access_level < C.AccessLevel.READ:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))
    df = T.seq_request_sample_table(
        session.get_pandas(Q.pd.seq_request_sample_table(seq_request_id), limit=None)
    )
    df["project"] = df["project_identifier"]
    df.loc[df["project"].isna(), "project"] = df.loc[
        df["project"].isna(), "project_title"
    ]
    df = df.drop(columns=["project_identifier", "project_title", "sample_id"])

    from ...components.tables import StaticSpreadsheet
    from ...components.tables.spreadsheet import TextColumn

    columns: list = [TextColumn("sample_name", "Sample Name", width=300)]
    for column in df.columns:
        if column not in {"sample_name", "project"}:
            columns.append(
                TextColumn(column, column.replace("_", " ").title(), width=200)
            )

    spreadsheet = StaticSpreadsheet(df, columns=columns)

    return responses.htmx_response(
        template="components/static-spreadsheet.html", seq_request=seq_request, spreadsheet=spreadsheet
    )


@router.post("/{seq_request_id}/self-assign")
def self_assign_seq_request(
    seq_request_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    current_user: models.User = Depends(dependencies.require_insider),
):
    """Quick-assign the current user from the dashboard. Assigning other users goes through AddSeqRequestAssigneeAction."""
    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    if current_user in seq_request.assignees:
        raise exc.BadRequestException("User is already an assignee.")

    seq_request.assignees.append(current_user)
    session.save(seq_request)

    return responses.htmx_response(flash=responses.flash("Assignee Added!", "success"))


@router.get("/{seq_request_id}/feed-assignees", dependencies=[Depends(dependencies.require_insider)])
def render_seq_request_feed_assignees(
    seq_request_id: int,
    session: SyncSession = Depends(dependencies.db_session),
):
    """Re-render the dashboard feed assign/unassign controls after a (un)assign."""
    seq_request = session.get_one(
        Q.seq_request.select(id=seq_request_id),
        options=[orm.selectinload(models.SeqRequest.assignees)],
    )
    return responses.htmx_response(template="components/dashboard/seq_request-assignees.html", seq_request=seq_request)


@router.delete("/{seq_request_id}/delete-file/{file_id}")
def delete_file(
    seq_request_id: int,
    file_id: int,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.WRITE:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    if (
        seq_request.status != C.SeqRequestStatus.DRAFT
        and access_level < C.AccessLevel.INSIDER
    ):
        raise exc.NoPermissionsException()

    file = session.get_one(Q.media_file.select(id=file_id))

    if file not in seq_request.media_files:
        raise exc.BadRequestException()

    file_path = os.path.join(config.settings.app_config.media_folder, file.path)
    if os.path.exists(file_path):
        os.remove(file_path)

    session.delete(file)

    return responses.htmx_response(
        redirect=request.url_for("seq_request_page", seq_request_id=seq_request_id),
        flash=responses.flash(f"Deleted file '{file.name}' from request.", "success"),
    )


@router.delete("/{seq_request_id}/remove-auth-form")
def remove_auth_form(
    seq_request_id: int,
    request: Request,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
    current_user: models.User = Depends(dependencies.require_user),
):
    seq_request = session.get_one(
        Q.seq_request.select(id=seq_request_id),
        options=[orm.selectinload(models.SeqRequest.seq_auth_form_file)],
    )

    if seq_request.seq_auth_form_file is None:
        raise exc.BadRequestException("No authorization form uploaded.")

    if access_level < C.AccessLevel.WRITE:
        raise exc.NoPermissionsException()

    if (
        seq_request.status != C.SeqRequestStatus.DRAFT
        and access_level < C.AccessLevel.INSIDER
    ):
        raise exc.NoPermissionsException()

    if (
        seq_request.status != C.SeqRequestStatus.DRAFT
        and not current_user.is_insider
    ):
        raise exc.NoPermissionsException()

    file = seq_request.seq_auth_form_file
    filepath = os.path.join(config.settings.app_config.media_folder, file.path)
    if os.path.exists(filepath):
        os.remove(filepath)

    session.delete(file)

    return responses.htmx_response(
        redirect=request.url_for("seq_request_page", seq_request_id=seq_request.id),
        flash=responses.flash("Authorization form removed!", "success"),
    )


@router.delete("/{seq_request_id}/remove-library/{library_id}")
def remove_library_from_request(
    seq_request_id: int,
    library_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.WRITE:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    if (
        seq_request.status != C.SeqRequestStatus.DRAFT
        and access_level < C.AccessLevel.INSIDER
    ):
        raise exc.NoPermissionsException()

    library = session.get_one(Q.library.select(id=library_id))

    if library.seq_request_id != seq_request.id:
        raise exc.BadRequestException()

    if library.status >= C.LibraryStatus.SEQUENCED and access_level < C.AccessLevel.ADMIN:
        raise exc.NoPermissionsException("Only admins can remove sequenced libraries.")

    session.delete(library)

    return responses.htmx_response(
        # redirect=request.url_for("seq_request_page", seq_request_id=seq_request_id),
        flash=responses.flash("Library removed!", "success"),
    )


@router.post("/{seq_request_id}/reseq-library/{library_id}")
def reseq_library(
    seq_request_id: int,
    library_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.WRITE:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))

    if (
        seq_request.status != C.SeqRequestStatus.DRAFT
        and access_level < C.AccessLevel.INSIDER
    ):
        raise exc.NoPermissionsException()

    library = session.get_one(Q.library.select(id=library_id))

    if library.seq_request_id != seq_request.id:
        raise exc.BadRequestException()

    with run_operation(session, create_ops.LIBRARY_RESEQ_SINGLE, subject=library):
        actions.clone_library(
            session=session,
            library_id=library.id,
            seq_request_id=seq_request.id,
            status=C.LibraryStatus.PREPARING,
            indexed=True,
        )

    return responses.htmx_response(
        # redirect=request.url_for("seq_request_page", seq_request_id=seq_request_id),
        flash=responses.flash("Library cloned!", "success"),
    )


@router.delete("/{seq_request_id}/remove-sample/{sample_id}")
def remove_sample_from_request(
    seq_request_id: int,
    sample_id: int,
    session: SyncSession = Depends(dependencies.db_session),
    access_level: C.AccessLevel = Depends(dependencies.seq_request_permissions),
):
    if access_level < C.AccessLevel.WRITE:
        raise exc.NoPermissionsException()

    seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))
    if seq_request.status != C.SeqRequestStatus.DRAFT and access_level < C.AccessLevel.ADMIN:
        raise exc.NoPermissionsException("Only admins can remove samples from a submitted request.")

    sample = session.get_one(Q.sample.select(id=sample_id))

    for library_link in sample.library_links:
        if library_link.library.seq_request_id != seq_request_id:
            continue
        session.delete(library_link.library)

    return responses.htmx_response(
        # redirect=request.url_for("seq_request_page", seq_request_id=seq_request_id),
        flash=responses.flash(
            "Removed all libraries associated with the sample.", "success"
        ),
    )

router.include_router(forms.models.SeqRequestForm.Router())
router.include_router(forms.actions.SubmitSeqRequestAction.Router())
router.include_router(forms.actions.AddSeqRequestAssigneeAction.Router())
router.include_router(forms.actions.AddSeqRequestShareEmailAction.Router())
router.include_router(forms.actions.ProcessSeqRequestAction.Router())
router.include_router(data_browser_router(DataScope(
    entity="seq_request", label="request", permissions=dependencies.seq_request_permissions,
    page_route="seq_request_page", tab="request-data_paths-tab",
)))
