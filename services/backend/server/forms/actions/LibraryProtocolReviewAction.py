"""Protocol and read structure of each library, as a spreadsheet: in a request's review (pooled and un-pooled
libraries) and as an optional lab prep step after 'Select Library Protocols'.

Columns: Library ("name [id]", read-only), Protocol (searched; empty = unknown; the protocols of the library's
service type are listed first) and the library's own Read Structure (prefilled with ``library._read_structure``
only; empty = the protocol's). The read structure is required when the protocol is unknown or has none.
"""
from typing import Any

import pandas as pd
from pydantic import BaseModel
from fastapi import Depends
from fastapi.responses import Response

from opengsync_db import models, SyncSession, queries as Q, categories as C

from ...core import checklists, exceptions as exc, responses, dependencies
from ...utils import parsing
from ...components import inputs
from ...components.tables.spreadsheet import DBObjectColumn
from ..HTMXForm import HTMXForm, htmx_route, FormFunc, RouteFunc
from ..common import protocol_columns


class LibraryProtocolRow(BaseModel):
    library_id: int
    protocol_id: int | None = None
    read_structure: str | None = None


class LibraryProtocolsAction(HTMXForm):
    """The spreadsheet shared by the request review and the lab prep step."""
    template_path = "actions/library-protocols.html"

    spreadsheet = inputs.spreadsheet.SpreadsheetInputField(
        columns=[
            DBObjectColumn(("library_id", "library_name"), "Library", 300, categories={}, required=True, unique=True, read_only=True),
            protocol_columns.protocol_column("protocol_id", "Protocol", 500),
            protocol_columns.read_structure_column(),
        ],
        allow_new_rows=False,
    )

    def __init__(self, libraries: list[models.Library], post_url: responses.URL, redirect_url: responses.URL) -> None:
        super().__init__()
        self.post_url = post_url
        self.redirect_url = redirect_url

        cells = {library.id: f"{library.name} [{library.id}]" for library in libraries}
        # Only the libraries of the context can be submitted
        self.spreadsheet.columns["Library"].set_categories(cells)  # type: ignore[attr-defined]
        protocol_columns.suggest_by_service_type(
            self.spreadsheet.columns["protocol_id"], "Library",  # type: ignore[arg-type]
            {cells[library.id]: library.service_type for library in libraries},
        )
        df = pd.DataFrame({
            "library_id": pd.Series([library.id for library in libraries], dtype=pd.Int64Dtype()),
            "library_name": [library.name for library in libraries],
            "protocol_id": pd.Series([library.protocol_id for library in libraries], dtype=pd.Int64Dtype()),
            # Only the library's own read structure: left empty, the protocol's is used
            "read_structure": [library._read_structure for library in libraries],
        })
        self.spreadsheet.configure(df=df, post_url=self.post_url, csrf_token=self.csrf_token_value)

    def library_scope(self) -> dict[str, Any]:
        """Filters of Q.library.select: the submitted ids must name libraries of the context (404 otherwise)."""
        raise NotImplementedError

    def save(self, session: SyncSession) -> None:
        df = self.spreadsheet.data
        protocol_columns.check_read_structures(self.spreadsheet, df)
        self.assert_valid()

        for _, row in parsing.safe_iter(df, LibraryProtocolRow):
            library = session.get_one(Q.library.select(id=row.library_id, **self.library_scope()))
            library.protocol_id = row.protocol_id
            library.read_structure = (row.read_structure or "").strip() or None
            session.save(library)

    def saved_response(self) -> Response:
        return responses.htmx_response(redirect=self.redirect_url, flash=responses.flash("Changes saved!", "success"))


class LibraryProtocolReviewAction(LibraryProtocolsAction):
    """'Check Library Protocols' in the review of a pooled or un-pooled library request (insiders)."""

    def __init__(self, seq_request: models.SeqRequest, libraries: list[models.Library]) -> None:
        self.seq_request = seq_request
        super().__init__(
            libraries,
            post_url=responses.url_for(f"{self.__class__.__name__}.Submit", seq_request_id=seq_request.id),
            redirect_url=responses.url_for("seq_request_page", seq_request_id=seq_request.id).include_query_params(tab="request-review-tab"),
        )

    def library_scope(self) -> dict[str, Any]:
        return {"seq_request_id": self.seq_request.id}

    @classmethod
    def Init(cls) -> FormFunc:
        def form(
            seq_request_id: int,
            session: SyncSession = Depends(dependencies.db_session),
            _=Depends(dependencies.require_insider),
        ) -> "LibraryProtocolReviewAction":
            seq_request = session.get_one(Q.seq_request.select(id=seq_request_id))
            if seq_request.submission_type not in [C.SubmissionType.POOLED_LIBRARIES, C.SubmissionType.UNPOOLED_LIBRARIES]:
                raise exc.BadRequestException("Library protocols are reviewed only for pooled or un-pooled library requests.")
            libraries = list(session.get_all(Q.library.select(seq_request_id=seq_request_id).order_by(models.Library.id.asc()), limit=None))
            return LibraryProtocolReviewAction(seq_request=seq_request, libraries=libraries)
        return form

    @htmx_route("GET", "/{seq_request_id}/library-protocols")
    def Begin(cls) -> RouteFunc:
        def route(
            form: "LibraryProtocolReviewAction" = Depends(LibraryProtocolReviewAction.Init()),
        ) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST", "/{seq_request_id}/library-protocols")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "LibraryProtocolReviewAction" = Depends(LibraryProtocolReviewAction.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
            current_user_id: int = Depends(dependencies.require_user_id),
        ) -> Response:
            seq_request = form.seq_request
            was_complete = seq_request.all_library_read_structures_set()
            form.save(session)
            # Autoflush: the query sees the changes
            if (is_complete := seq_request.all_library_read_structures_set()) != was_complete:
                checklists.log_step(session, seq_request, "check_protocols", checked=is_complete, actor_id=current_user_id)
            return form.saved_response()
        return route


class LabPrepLibraryProtocolsAction(LibraryProtocolsAction):
    """Optional lab prep step after 'Select Library Protocols': override protocols and read structures (insiders)."""

    def __init__(self, lab_prep: models.LabPrep) -> None:
        self.lab_prep = lab_prep
        super().__init__(
            list(lab_prep.libraries),
            post_url=responses.url_for(f"{self.__class__.__name__}.Submit", lab_prep_id=lab_prep.id),
            redirect_url=responses.url_for("lab_prep_page", lab_prep_id=lab_prep.id).include_query_params(tab="lab_prep-checklist-tab"),
        )

    def library_scope(self) -> dict[str, Any]:
        return {"lab_prep_id": self.lab_prep.id}

    @classmethod
    def Init(cls) -> FormFunc:
        def form(
            lab_prep_id: int,
            session: SyncSession = Depends(dependencies.db_session),
            _=Depends(dependencies.require_insider),
        ) -> "LabPrepLibraryProtocolsAction":
            lab_prep = session.get_one(Q.lab_prep.select(id=lab_prep_id))
            if lab_prep.status >= C.PrepStatus.COMPLETED:
                raise exc.BadRequestException("Completed lab preps cannot be edited.")
            if not lab_prep.libraries:
                raise exc.BadRequestException("The lab prep has no libraries.")
            return LabPrepLibraryProtocolsAction(lab_prep)
        return form

    @htmx_route("GET", "/lab-preps/{lab_prep_id}/library-protocols")
    def Begin(cls) -> RouteFunc:
        def route(
            form: "LabPrepLibraryProtocolsAction" = Depends(LabPrepLibraryProtocolsAction.Init()),
        ) -> Response:
            return form.make_response()
        return route

    @htmx_route("POST", "/lab-preps/{lab_prep_id}/library-protocols")
    def Submit(cls) -> RouteFunc:
        def route(
            form: "LabPrepLibraryProtocolsAction" = Depends(LabPrepLibraryProtocolsAction.Validate()),
            session: SyncSession = Depends(dependencies.db_session),
        ) -> Response:
            form.save(session)
            return form.saved_response()
        return route
