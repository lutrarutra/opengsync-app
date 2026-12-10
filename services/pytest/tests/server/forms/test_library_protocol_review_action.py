"""LibraryProtocolReviewAction: the 'Check Library Protocols' review step of pooled / un-pooled library requests.

Insider-only (INSIDER on the request). One row per library of the request: Library
("name [id]", read-only), Protocol (searched QueryColumn; empty = unknown) and the library's
own Read Structure (prefilled with ``library._read_structure`` only; empty = the protocol's).
The read structure is required when the protocol is unknown or has none. Submitting saves both
and redirects to the review tab; a change of the derived ``check_protocols`` step is logged.
"""

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ...db.create_units import create_library, create_protocol, create_seq_request
from .._http import assert_flash, assert_form_invalid, assert_htmx_redirect, get, post_form, spreadsheet_payload
from ..workflows.library_annotation._workflow import spreadsheet_records
from ..workflows._spreadsheet import query_suggestions

COLUMNS = ["Library", "Protocol", "Read Structure"]
READ_STRUCTURE = "28T,10B,10B,90T"


def _path(client: TestClient, req: "Request", route: str = "Begin") -> str:
    return client.app.url_path_for(f"LibraryProtocolReviewAction.{route}", seq_request_id=req.seq_request.id)  # type: ignore[attr-defined]


def _cell(library: models.Library) -> str:
    return f"{library.name} [{library.id}]"


class Request:
    """A pooled-libraries request with libraries a, b; protocol ``p`` has a read structure, ``p_none`` has none."""

    def __init__(self, session: SyncSession, user: models.User, submission_type: C.SubmissionType = C.SubmissionType.POOLED_LIBRARIES):
        self.session = session
        self.seq_request = create_seq_request(session, user, submission_type=submission_type)
        self.a = create_library(session, user, self.seq_request)
        self.b = create_library(session, user, self.seq_request)
        self.p = create_protocol(session)
        self.p.read_structure = READ_STRUCTURE
        self.p_none = create_protocol(session)
        session.commit()

    def library(self, library: models.Library) -> models.Library:
        self.session.expire_all()
        return self.session.get_one(Q.library.select(id=library.id))

    def logs(self) -> list[tuple[str, bool]]:
        self.session.expire_all()
        return [(log.step, log.checked) for log in self.session.execute(
            sa.select(models.ChecklistLog).where(models.ChecklistLog.seq_request_id == self.seq_request.id).order_by(models.ChecklistLog.id)
        ).scalars()]


@pytest.fixture
def req(session: SyncSession, user) -> Request:
    return Request(session, user)


def _submit(client: TestClient, req: Request, token: str, rows: list[list]):
    return post_form(client, _path(client, req, "Submit"), spreadsheet_payload(COLUMNS, rows), token=token)


# ── Render ──────────────────────────────────────────────────────────────────


def test_begin_prefills_protocol_and_own_read_structure(client: TestClient, session: SyncSession, req: Request, insider_token: str):
    req.a.protocol_id = req.p.id
    req.b.protocol_id = req.p_none.id
    req.b.read_structure = "50T,8B,8B,50T"
    session.commit()

    response = get(client, _path(client, req), insider_token)

    assert response.status_code == 200, response.text
    records = spreadsheet_records(response)
    assert [record["Library"] for record in records] == [_cell(req.a), _cell(req.b)]
    assert [record["Protocol"] for record in records] == [req.p.id, req.p_none.id]
    # The protocol's read structure is not copied in
    assert [record["Read Structure"] for record in records] == ["", "50T,8B,8B,50T"]


def test_protocols_of_the_librarys_service_type_are_suggested(client: TestClient, session: SyncSession, req: Request, insider_token: str):
    """Until something is typed, the protocol editor lists the protocols of the library's service type; Custom
    libraries (and typing) search all of them."""
    req.a.service_type = C.ServiceType.BULK_RNA_SEQ
    session.commit()

    suggest = query_suggestions(get(client, _path(client, req), insider_token), "Protocol")

    assert suggest is not None
    column, rows = suggest
    assert column == 0  # the Library column
    assert rows == {
        _cell(req.a): {"params": {"service_type_in": f"[{C.ServiceType.BULK_RNA_SEQ.id}]"}, "hint": f"{C.ServiceType.BULK_RNA_SEQ.label} protocols"},
    }  # b is a Custom library: no entry


@pytest.mark.parametrize("submission_type", [C.SubmissionType.RAW_SAMPLES, C.SubmissionType.QC_ONLY])
def test_other_submission_types_are_rejected(client: TestClient, session: SyncSession, user, insider_token: str, submission_type):
    req = Request(session, user, submission_type=submission_type)
    assert get(client, _path(client, req), insider_token).status_code == 400


def test_client_is_denied(client: TestClient, req: Request, user_token: str):
    assert get(client, _path(client, req), user_token).status_code == 403
    assert _submit(client, req, user_token, [[_cell(req.a), req.p.id, "50T,8B,8B,50T"]]).status_code == 403
    assert req.library(req.a).protocol_id is None


# ── Submit ──────────────────────────────────────────────────────────────────


def test_submit_saves_protocols_and_read_structures(client: TestClient, req: Request, insider, insider_token: str):
    response = _submit(client, req, insider_token, [
        [_cell(req.a), req.p.id, ""],
        [_cell(req.b), "", " 50t, 8b,8B , 50T "],
    ])

    assert_htmx_redirect(response, f"/seq_requests/{req.seq_request.id}")
    assert "request-review-tab" in response.headers["HX-Redirect"]
    assert_flash(response, "Changes saved!", "success")
    a, b = req.library(req.a), req.library(req.b)
    assert (a.protocol_id, a._read_structure, a.read_structure) == (req.p.id, None, READ_STRUCTURE)
    assert (b.protocol_id, b._read_structure, b.read_structure) == (None, "50T,8B,8B,50T", "50T,8B,8B,50T")
    # The derived step became complete
    assert req.logs() == [("check_protocols", True)]


def test_empty_read_structure_clears_the_override(client: TestClient, session: SyncSession, req: Request, insider_token: str):
    req.a.protocol_id = req.p.id
    req.a.read_structure = "50T,8B,8B,50T"
    session.commit()

    response = _submit(client, req, insider_token, [[_cell(req.a), req.p.id, ""], [_cell(req.b), req.p.id, ""]])

    assert_htmx_redirect(response, f"/seq_requests/{req.seq_request.id}")
    assert req.library(req.a)._read_structure is None
    assert req.library(req.a).read_structure == READ_STRUCTURE


@pytest.mark.parametrize("protocol", [None, "p_none"])
def test_read_structure_required_without_protocol_read_structure(
    client: TestClient, req: Request, insider_token: str, protocol: str | None,
):
    protocol_id = getattr(req, protocol).id if protocol else ""

    response = _submit(client, req, insider_token, [[_cell(req.a), protocol_id, ""], [_cell(req.b), req.p.id, ""]])

    assert_form_invalid(response, "Read structure is required")
    assert req.library(req.a).protocol_id is None
    assert req.library(req.b).protocol_id is None
    assert req.logs() == []


def test_unchanged_completion_is_not_logged(client: TestClient, req: Request, insider_token: str):
    _submit(client, req, insider_token, [[_cell(req.a), req.p.id, ""], [_cell(req.b), req.p.id, ""]])
    _submit(client, req, insider_token, [[_cell(req.a), req.p.id, "50T,8B,8B,50T"], [_cell(req.b), req.p.id, ""]])

    assert req.logs() == [("check_protocols", True)]


def test_completion_regained_after_protocol_change_is_logged_again(client: TestClient, session: SyncSession, req: Request, insider_token: str):
    _submit(client, req, insider_token, [[_cell(req.a), req.p.id, ""], [_cell(req.b), req.p.id, ""]])

    # The protocol loses its read structure: the step is no longer complete
    protocol = session.get_one(sa.select(models.Protocol).where(models.Protocol.id == req.p.id))
    protocol.read_structure = None
    session.commit()
    response = _submit(client, req, insider_token, [[_cell(req.a), req.p_none.id, "50T,8B,8B,50T"], [_cell(req.b), "", "50T,8B,8B,50T"]])
    assert_htmx_redirect(response, f"/seq_requests/{req.seq_request.id}")

    # Was incomplete before the submit (protocol changed), complete after
    assert req.logs() == [("check_protocols", True), ("check_protocols", True)]


def test_library_of_another_request_is_rejected(client: TestClient, session: SyncSession, req: Request, user, insider_token: str):
    outsider = create_library(session, user, create_seq_request(session, user))
    session.commit()

    response = _submit(client, req, insider_token, [[_cell(outsider), req.p.id, ""]])

    assert_form_invalid(response)
    assert req.library(outsider).protocol_id is None


@pytest.mark.parametrize("read_structure, message", [
    ("R1:28", "Invalid read 1 'R1:28'"),
    ("28T,,90T", "Read 2 is empty"),
    ("28T,10X,90T", "Invalid read 2 '10X'"),
])
def test_read_structure_must_be_in_read_structure_notation(
    client: TestClient, req: Request, insider_token: str, read_structure: str, message: str,
):
    response = _submit(client, req, insider_token, [[_cell(req.a), "", read_structure], [_cell(req.b), req.p.id, ""]])

    assert_form_invalid(response, message)
    assert req.library(req.a)._read_structure is None
    assert req.library(req.b).protocol_id is None
