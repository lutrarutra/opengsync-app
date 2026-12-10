"""LabPrepLibraryProtocolsAction: the optional lab prep step 'Override Protocols and Read Structures'.

Insider-only, after 'Select Library Protocols' (which stays kit mapping + protocol spreadsheet). One row per
library of the prep: Library ("name [id]", read-only), Protocol (empty = unknown) and the library's own Read
Structure (prefilled with ``library._read_structure`` only; empty = the protocol's). The read structure is
required when the protocol is unknown or has none. Not counted in the checklist: 'Select Library Protocols'
still only needs a protocol per library.
"""

import pytest
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ...db.create_units import create_lab_prep, create_library, create_protocol, create_seq_request
from .._http import assert_flash, assert_form_invalid, assert_htmx_redirect, get, post_form, spreadsheet_payload
from ..workflows.library_annotation._workflow import spreadsheet_records
from ..workflows._spreadsheet import query_suggestions

COLUMNS = ["Library", "Protocol", "Read Structure"]
READ_STRUCTURE = "28T,10B,10B,90T"


def _path(client: TestClient, prep: "Prep", route: str = "Begin") -> str:
    return client.app.url_path_for(f"LabPrepLibraryProtocolsAction.{route}", lab_prep_id=prep.lab_prep.id)  # type: ignore[attr-defined]


def _cell(library: models.Library) -> str:
    return f"{library.name} [{library.id}]"


class Prep:
    """A lab prep with libraries a, b; protocol ``p`` has a read structure, ``p_none`` has none."""

    def __init__(self, session: SyncSession, user: models.User, insider: models.User):
        self.session = session
        self.lab_prep = create_lab_prep(session, insider)
        seq_request = create_seq_request(session, user)
        self.a, self.b = (create_library(session, user, seq_request) for _ in range(2))
        for library in (self.a, self.b):
            library.lab_prep_id = self.lab_prep.id
        self.p = create_protocol(session)
        self.p.read_structure = READ_STRUCTURE
        self.p_none = create_protocol(session)
        session.commit()

    def library(self, library: models.Library) -> models.Library:
        self.session.expire_all()
        return self.session.get_one(Q.library.select(id=library.id))


@pytest.fixture
def prep(session: SyncSession, user, insider) -> Prep:
    return Prep(session, user, insider)


def _submit(client: TestClient, prep: Prep, token: str, rows: list[list]):
    return post_form(client, _path(client, prep, "Submit"), spreadsheet_payload(COLUMNS, rows), token=token)


def test_begin_prefills_protocol_and_own_read_structure(client: TestClient, session: SyncSession, prep: Prep, insider_token: str):
    prep.a.protocol_id = prep.p.id
    prep.b.read_structure = "50T,8B,8B,50T"
    session.commit()

    response = get(client, _path(client, prep), insider_token)

    assert response.status_code == 200, response.text
    records = spreadsheet_records(response)
    assert [record["Library"] for record in records] == [_cell(prep.a), _cell(prep.b)]
    assert [record["Protocol"] for record in records] == [prep.p.id, ""]
    assert [record["Read Structure"] for record in records] == ["", "50T,8B,8B,50T"]


def test_protocols_of_the_librarys_service_type_are_suggested(client: TestClient, session: SyncSession, prep: Prep, insider_token: str):
    prep.a.service_type = C.ServiceType.BULK_RNA_SEQ
    session.commit()

    suggest = query_suggestions(get(client, _path(client, prep), insider_token), "Protocol")

    assert suggest is not None
    assert suggest[0] == 0
    assert set(suggest[1]) == {_cell(prep.a)}  # b is a Custom library


def test_submit_saves_protocols_and_read_structures(client: TestClient, prep: Prep, insider_token: str):
    response = _submit(client, prep, insider_token, [
        [_cell(prep.a), prep.p.id, ""],
        [_cell(prep.b), "", " 50t, 8b,8B , 50T "],
    ])

    assert_htmx_redirect(response, f"/lab_preps/{prep.lab_prep.id}")
    assert "lab_prep-checklist-tab" in response.headers["HX-Redirect"]
    assert_flash(response, "Changes saved!", "success")
    a, b = prep.library(prep.a), prep.library(prep.b)
    assert (a.protocol_id, a._read_structure, a.read_structure) == (prep.p.id, None, READ_STRUCTURE)
    assert (b.protocol_id, b._read_structure, b.read_structure) == (None, "50T,8B,8B,50T", "50T,8B,8B,50T")


def test_empty_read_structure_clears_the_override(client: TestClient, session: SyncSession, prep: Prep, insider_token: str):
    prep.a.protocol_id = prep.p.id
    prep.a.read_structure = "50T,8B,8B,50T"
    session.commit()

    response = _submit(client, prep, insider_token, [[_cell(prep.a), prep.p.id, ""], [_cell(prep.b), prep.p.id, ""]])

    assert_htmx_redirect(response, f"/lab_preps/{prep.lab_prep.id}")
    assert prep.library(prep.a)._read_structure is None
    assert prep.library(prep.a).read_structure == READ_STRUCTURE


@pytest.mark.parametrize("protocol", [None, "p_none"])
def test_read_structure_required_without_protocol_read_structure(client: TestClient, prep: Prep, insider_token: str, protocol: str | None):
    protocol_id = getattr(prep, protocol).id if protocol else ""

    response = _submit(client, prep, insider_token, [[_cell(prep.a), protocol_id, ""], [_cell(prep.b), prep.p.id, ""]])

    assert_form_invalid(response, "Read structure is required")
    assert prep.library(prep.b).protocol_id is None


@pytest.mark.parametrize("read_structure, message", [("R1:28", "Invalid read 1 'R1:28'"), ("28T,,90T", "Read 2 is empty")])
def test_read_structure_must_be_in_read_structure_notation(client: TestClient, prep: Prep, insider_token: str, read_structure: str, message: str):
    response = _submit(client, prep, insider_token, [[_cell(prep.a), "", read_structure]])

    assert_form_invalid(response, message)
    assert prep.library(prep.a)._read_structure is None


def test_library_of_another_prep_is_rejected(client: TestClient, session: SyncSession, prep: Prep, user, insider_token: str):
    outsider = create_library(session, user, create_seq_request(session, user))
    session.commit()

    response = _submit(client, prep, insider_token, [[_cell(outsider), prep.p.id, ""]])

    assert_form_invalid(response)
    assert prep.library(outsider).protocol_id is None


def test_client_is_denied(client: TestClient, prep: Prep, user_token: str):
    assert get(client, _path(client, prep), user_token).status_code == 403
    assert _submit(client, prep, user_token, [[_cell(prep.a), prep.p.id, ""]]).status_code == 403
    assert prep.library(prep.a).protocol_id is None


# ── the lab prep checklist ──────────────────────────────────────────────────


def test_completed_prep_is_rejected(client: TestClient, session: SyncSession, prep: Prep, insider_token: str):
    """Matches the disabled Begin button: completed preps cannot be edited."""
    prep.lab_prep.status = C.PrepStatus.COMPLETED
    session.commit()

    assert get(client, _path(client, prep), insider_token).status_code == 400
    response = _submit(client, prep, insider_token, [[_cell(prep.a), prep.p.id, ""], [_cell(prep.b), prep.p.id, ""]])
    assert response.status_code == 400
    assert prep.library(prep.a).protocol_id is None


def test_prep_without_libraries_is_rejected(client: TestClient, session: SyncSession, insider, insider_token: str):
    """Matches the disabled Begin button: nothing to edit without libraries."""
    lab_prep = create_lab_prep(session, insider)
    session.commit()
    path = client.app.url_path_for("LabPrepLibraryProtocolsAction.Begin", lab_prep_id=lab_prep.id)  # type: ignore[attr-defined]

    assert get(client, path, insider_token).status_code == 400


def test_checklist_shows_the_optional_step(client: TestClient, session: SyncSession, prep: Prep, insider_token: str):
    prep.a.protocol_id = prep.p.id
    prep.b.read_structure = "50T,8B,8B,50T"
    session.commit()

    response = get(client, f"/htmx/lab_preps/{prep.lab_prep.id}/checklist", insider_token, htmx=True)

    assert response.status_code == 200, response.text
    assert "🔘 Override Protocols and Read Structures (Optional)" in response.text
    assert _path(client, prep) in response.text
    assert "(protocol)" in response.text and "(library)" in response.text
    assert "no read structure:" not in response.text


def test_checklist_shows_the_step_undone_while_a_read_structure_is_missing(
    client: TestClient, session: SyncSession, prep: Prep, insider_token: str
):
    prep.a.protocol_id = prep.p.id
    prep.b.protocol_id = prep.p_none.id  # protocol without a read structure, no own one
    session.commit()

    response = get(client, f"/htmx/lab_preps/{prep.lab_prep.id}/checklist", insider_token, htmx=True)

    assert response.status_code == 200, response.text
    assert "⚠️ Override Protocols and Read Structures (Optional)" in response.text
    assert "1 library has no read structure: " + prep.b.name in response.text


def test_read_structures_set_skips_inactive_libraries(session: SyncSession, prep: Prep):
    def checklist():
        session.expire_all()
        return session.get_one(Q.lab_prep.select(id=prep.lab_prep.id)).get_checklist()

    prep.a.protocol_id = prep.p.id
    session.commit()
    assert checklist()["read_structures_set"] is False
    assert checklist()["libraries_read_structure_missing"] == [prep.b.name]

    prep.library(prep.b).status = C.LibraryStatus.FAILED
    session.commit()
    assert checklist()["read_structures_set"] is True
    assert checklist()["libraries_read_structure_missing"] == []


def test_select_protocols_step_still_only_needs_a_protocol(session: SyncSession, prep: Prep):
    """The override step does not change 'Select Library Protocols': a protocol per library, read structure or not."""
    def protocols_selected():
        session.expire_all()
        return session.get_one(Q.lab_prep.select(id=prep.lab_prep.id)).get_checklist()["protocols_selected"]

    prep.a.protocol_id = prep.p_none.id
    prep.b.read_structure = "50T,8B,8B,50T"  # own read structure, but no protocol
    session.commit()
    assert protocols_selected() is False

    prep.library(prep.b).protocol_id = prep.p_none.id
    session.commit()
    assert protocols_selected() is True
