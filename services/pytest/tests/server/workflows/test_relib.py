"""RelibWorkflow: selection, spreadsheet editing, navigation, and authorization."""

import json
import uuid

import pytest
from redis import Redis

from opengsync_db import SyncSession, categories as C, queries as Q

from ...db.create_units import create_library, create_protocol, create_seq_request
from .library_annotation._workflow import spreadsheet_records
from .._http import (
    OpenGSyncTestClient,
    assert_form_invalid,
    assert_flash,
    assert_htmx_redirect,
    get,
    post_form,
    post_form_csrf_mismatch,
    spreadsheet_payload,
)


RELIB_PREFIX = "/htmx/workflows/relib"
TABLE_COLUMNS = [
    "Library ID",
    "Name",
    "Library Type",
    "Assay/Service Type",
    "Nuclei",
]


def _table_payload(*rows: list[object]) -> dict[str, str]:
    return spreadsheet_payload(TABLE_COLUMNS, list(rows))


def _create_relib_libraries(session: SyncSession, user) -> tuple:
    seq_request = create_seq_request(session, user)
    library_a = create_library(session, user, seq_request)
    library_a.sample_name = "Sample_A"
    library_b = create_library(session, user, seq_request)
    library_b.sample_name = "Sample_B"
    session.commit()
    return seq_request, library_a, library_b


def _begin_and_select(
    client: OpenGSyncTestClient,
    token: str,
    seq_request_id: int,
    library_ids: list[int],
) -> dict[str, str]:
    params = {"uuid": str(uuid.uuid4()), "seq_request_id": seq_request_id}
    begun = get(client, f"{RELIB_PREFIX}/begin", token, params=params)
    assert begun.status_code == 200

    selected = post_form(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": json.dumps(library_ids)},
        token=token,
        params=params,
    )
    assert selected.status_code == 200
    assert "Edit Libraries" in selected.text
    return params


def test_relib_begin_requires_insider_and_valid_context(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    user_token: str,
    insider_token: str,
):
    seq_request = create_seq_request(session, user)
    session.commit()

    assert get(
        client,
        f"{RELIB_PREFIX}/begin",
        user_token,
        params={"seq_request_id": seq_request.id},
    ).status_code == 403
    assert get(
        client,
        f"{RELIB_PREFIX}/begin",
        insider_token,
        params={"seq_request_id": 999999},
    ).status_code == 404
    assert get(
        client,
        f"{RELIB_PREFIX}/begin",
        insider_token,
        params={"lab_prep_id": 999999},
    ).status_code == 404


def test_relib_selects_multiple_libraries_updates_values_and_cleans_state(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, library_b = _create_relib_libraries(session, user)
    params = _begin_and_select(
        client,
        insider_token,
        seq_request.id,
        [library_a.id, library_b.id],
    )

    response = post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        _table_payload(
            [
                library_a.id,
                "Sample_A_Updated",
                C.LibraryType.WGS.display_name,
                C.ServiceType.WGS.display_name,
                "Yes",
            ],
            [
                library_b.id,
                "Sample_B_Updated",
                C.LibraryType.BULK_RNA_SEQ.display_name,
                C.ServiceType.BULK_RNA_SEQ.display_name,
                "No",
            ],
        ),
        token=insider_token,
        params=params,
    )

    assert_htmx_redirect(response, f"/seq_requests/{seq_request.id}")
    assert_flash(response, "Changes Saved!", "success")

    session.expire_all()
    updated_a = session.get_one(Q.library.select(id=library_a.id))
    updated_b = session.get_one(Q.library.select(id=library_b.id))
    assert updated_a.sample_name == "Sample_A_Updated"
    assert updated_a.name == "Sample_A_Updated_WGS"
    assert updated_a.type == C.LibraryType.WGS
    assert updated_a.service_type == C.ServiceType.WGS
    assert updated_a.nuclei_isolation is True
    assert updated_b.sample_name == "Sample_B_Updated"
    # The library name follows the sample name and type: it cannot be edited separately
    assert updated_b.name == "Sample_B_Updated_BULKRNA"
    assert updated_b.type == C.LibraryType.BULK_RNA_SEQ
    assert updated_b.nuclei_isolation is False

    leftover = Redis(connection_pool=client.app.state.redis_pool).keys(
        f"RelibWorkflow:{params['uuid']}:*"
    )
    assert leftover == []


def test_relib_rejects_empty_selection_invalid_table_and_csrf(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, _ = _create_relib_libraries(session, user)
    params = {"uuid": str(uuid.uuid4()), "seq_request_id": seq_request.id}
    assert get(client, f"{RELIB_PREFIX}/begin", insider_token, params=params).status_code == 200

    assert_form_invalid(post_form(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": "[]"},
        token=insider_token,
        params=params,
    ), "Please select at least one item.")
    assert_form_invalid(post_form_csrf_mismatch(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": json.dumps([library_a.id])},
        token=insider_token,
        params=params,
    ))

    selected = post_form(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": json.dumps([library_a.id])},
        token=insider_token,
        params=params,
    )
    assert selected.status_code == 200

    missing_column = spreadsheet_payload(
        TABLE_COLUMNS[:-1],
        [[
            library_a.id,
            library_a.sample_name,
            C.LibraryType.BULK_RNA_SEQ.display_name,
            C.ServiceType.BULK_RNA_SEQ.display_name,
        ]],
    )
    assert_form_invalid(post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        missing_column,
        token=insider_token,
        params=params,
    ), "Missing required column")

    invalid_category = _table_payload(
        [
            library_a.id,
            library_a.sample_name,
            "Not a library type",
            C.ServiceType.BULK_RNA_SEQ.display_name,
            "No",
        ],
    )
    assert_form_invalid(post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        invalid_category,
        token=insider_token,
        params=params,
    ), "Invalid category")

    assert_form_invalid(post_form_csrf_mismatch(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        _table_payload(
            [
                library_a.id,
                library_a.sample_name,
                C.LibraryType.BULK_RNA_SEQ.display_name,
                C.ServiceType.BULK_RNA_SEQ.display_name,
                "No",
            ],
        ),
        token=insider_token,
        params=params,
    ))

    session.expire_all()
    unchanged = session.get_one(Q.library.select(id=library_a.id))
    assert unchanged.sample_name == library_a.sample_name
    assert unchanged.name == library_a.name


def test_relib_previous_navigation_preserves_selection_and_table_state(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, _ = _create_relib_libraries(session, user)
    params = _begin_and_select(client, insider_token, seq_request.id, [library_a.id])

    previous = get(
        client,
        f"{RELIB_PREFIX}/select-samples",
        insider_token,
        params=params,
    )
    assert previous.status_code == 200
    assert str(library_a.id) in previous.text

    table = get(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        insider_token,
        params=params,
    )
    assert table.status_code == 200
    assert library_a.sample_name in table.text


def test_relib_lab_prep_context_redirects_to_lab_prep(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    lab_prep = session.save(Q.lab_prep.create(
        name="Relib prep",
        creator=user,
        number=1,
        checklist_type=C.LabChecklistType.RNA_SEQ,
        service_type=C.ServiceType.BULK_RNA_SEQ,
    ), flush=True)
    seq_request = create_seq_request(session, user)
    library = create_library(session, user, seq_request)
    library.sample_name = "Prep_Sample"
    library.lab_prep_id = lab_prep.id
    session.commit()

    params = {"uuid": str(uuid.uuid4()), "lab_prep_id": lab_prep.id}
    assert get(client, f"{RELIB_PREFIX}/begin", insider_token, params=params).status_code == 200
    selected = post_form(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": json.dumps([library.id])},
        token=insider_token,
        params=params,
    )
    assert selected.status_code == 200

    response = post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        _table_payload(
            [
                library.id,
                library.sample_name,
                C.LibraryType.BULK_RNA_SEQ.display_name,
                C.ServiceType.BULK_RNA_SEQ.display_name,
                "No",
            ],
        ),
        token=insider_token,
        params=params,
    )

    assert_htmx_redirect(response, f"/lab_preps/{lab_prep.id}")


def test_relib_rejects_library_outside_requested_sequence_request(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    request_a = create_seq_request(session, user)
    request_b = create_seq_request(session, user)
    library_b = create_library(session, user, request_b)
    session.commit()
    params = {"uuid": str(uuid.uuid4()), "seq_request_id": request_a.id}

    assert get(client, f"{RELIB_PREFIX}/begin", insider_token, params=params).status_code == 200
    response = post_form(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": json.dumps([library_b.id])},
        token=insider_token,
        params=params,
    )

    assert response.status_code == 202


def _row_with_protocol(library, protocol: int | str | None) -> list[object]:
    """Row of the table with a Protocol cell: the query column submits the protocol id, unresolved text stays text."""
    return [
        library.id,
        library.sample_name,
        C.LibraryType.BULK_RNA_SEQ.display_name,
        C.ServiceType.BULK_RNA_SEQ.display_name,
        "No",
        protocol,
    ]


def test_relib_bulk_sets_and_clears_protocols(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, library_b = _create_relib_libraries(session, user)
    old_protocol = create_protocol(session)
    new_protocol = create_protocol(session)
    library_b.protocol_id = old_protocol.id
    session.commit()

    params = _begin_and_select(client, insider_token, seq_request.id, [library_a.id, library_b.id])

    response = post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        spreadsheet_payload(
            TABLE_COLUMNS + ["Protocol"],
            [_row_with_protocol(library_a, new_protocol.id), _row_with_protocol(library_b, None)],
        ),
        token=insider_token,
        params=params,
    )

    assert_htmx_redirect(response, f"/seq_requests/{seq_request.id}")
    session.expire_all()
    assert session.get_one(Q.library.select(id=library_a.id)).protocol_id == new_protocol.id
    assert session.get_one(Q.library.select(id=library_b.id)).protocol_id is None


def test_relib_table_prefills_current_protocol(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, _ = _create_relib_libraries(session, user)
    protocol = create_protocol(session)
    library_a.protocol_id = protocol.id
    session.commit()

    params = {"uuid": str(uuid.uuid4()), "seq_request_id": seq_request.id}
    assert get(client, f"{RELIB_PREFIX}/begin", insider_token, params=params).status_code == 200
    selected = post_form(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": json.dumps([library_a.id])},
        token=insider_token,
        params=params,
    )

    assert selected.status_code == 200
    # The cell holds the id, the column's labels name it
    assert f'"{protocol.id}": "{protocol.name}"' in selected.text


def test_relib_protocol_column_queries_protocols(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, _ = _create_relib_libraries(session, user)

    params = {"uuid": str(uuid.uuid4()), "seq_request_id": seq_request.id}
    assert get(client, f"{RELIB_PREFIX}/begin", insider_token, params=params).status_code == 200
    selected = post_form(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": json.dumps([library_a.id])},
        token=insider_token,
        params=params,
    )

    assert selected.status_code == 200
    assert "type: jssQueryColumn" in selected.text
    assert "/htmx/protocols/query" in selected.text


@pytest.mark.parametrize("protocol", ["Not a protocol", 2_000_000_000])
def test_relib_rejects_unknown_protocol(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
    protocol: str | int,
):
    seq_request, library_a, _ = _create_relib_libraries(session, user)
    params = _begin_and_select(client, insider_token, seq_request.id, [library_a.id])

    response = post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        spreadsheet_payload(TABLE_COLUMNS + ["Protocol"], [_row_with_protocol(library_a, protocol)]),
        token=insider_token,
        params=params,
    )

    assert_form_invalid(response, "Unknown protocol")
    session.expire_all()
    assert session.get_one(Q.library.select(id=library_a.id)).protocol_id is None


def test_relib_invalid_table_keeps_protocol_names(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, library_b = _create_relib_libraries(session, user)
    protocol = create_protocol(session)
    session.commit()
    params = _begin_and_select(client, insider_token, seq_request.id, [library_a.id, library_b.id])

    response = post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        spreadsheet_payload(
            TABLE_COLUMNS + ["Protocol"],
            [_row_with_protocol(library_a, protocol.id), _row_with_protocol(library_b, "Not a protocol")],
        ),
        token=insider_token,
        params=params,
    )

    assert_form_invalid(response, "Unknown protocol")
    # The table is shown again with the submitted protocol named
    assert f'"{protocol.id}": "{protocol.name}"' in response.text


def test_relib_without_protocol_column_keeps_protocol(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, _ = _create_relib_libraries(session, user)
    protocol = create_protocol(session)
    library_a.protocol_id = protocol.id
    session.commit()

    params = _begin_and_select(client, insider_token, seq_request.id, [library_a.id])

    response = post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        _table_payload(_row_with_protocol(library_a, None)[:-1]),
        token=insider_token,
        params=params,
    )

    assert_htmx_redirect(response, f"/seq_requests/{seq_request.id}")
    session.expire_all()
    assert session.get_one(Q.library.select(id=library_a.id)).protocol_id == protocol.id


# ── Expired / missing workflow state ────────────────────────────────────────

EXPIRED = "This library edit has expired. Please start again."


def _row(library, sample_name: str) -> list[object]:
    return _row_with_protocol(library, None)[:-1][:1] + [sample_name] + _row_with_protocol(library, None)[2:-1]


def test_relib_table_without_workflow_state_is_rejected(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    """A fresh or expired UUID cannot open or submit the table (the state holds the selection)."""
    seq_request, library_a, _ = _create_relib_libraries(session, user)
    params = {"uuid": str(uuid.uuid4()), "seq_request_id": seq_request.id}

    for path in ("library-edit-table", "select-samples"):
        response = get(client, f"{RELIB_PREFIX}/{path}", insider_token, params=params)
        assert response.status_code == 400, (path, response.status_code)
        assert EXPIRED in response.text

    response = post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        _table_payload(_row(library_a, "Forged_Sample")),
        token=insider_token,
        params=params,
    )

    assert response.status_code == 400
    session.expire_all()
    assert session.get_one(Q.library.select(id=library_a.id)).sample_name == "Sample_A"


def test_relib_table_cannot_be_submitted_twice(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    """Completion clears the state, so re-posting the table is rejected."""
    seq_request, library_a, _ = _create_relib_libraries(session, user)
    params = _begin_and_select(client, insider_token, seq_request.id, [library_a.id])
    url = f"{RELIB_PREFIX}/library-edit-table"

    assert_htmx_redirect(post_form(client, url, _table_payload(_row(library_a, "Sample_A_1")), token=insider_token, params=params), "/seq_requests/")
    response = post_form(client, url, _table_payload(_row(library_a, "Sample_A_2")), token=insider_token, params=params)

    assert response.status_code == 400
    session.expire_all()
    assert session.get_one(Q.library.select(id=library_a.id)).sample_name == "Sample_A_1"


def test_relib_table_rejects_libraries_that_were_not_selected(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, library_b = _create_relib_libraries(session, user)
    params = _begin_and_select(client, insider_token, seq_request.id, [library_a.id])

    response = post_form(
        client,
        f"{RELIB_PREFIX}/library-edit-table",
        _table_payload(_row(library_a, "Sample_A_New"), _row(library_b, "Sample_B_New")),
        token=insider_token,
        params=params,
    )

    assert_form_invalid(response, "not selected")
    session.expire_all()
    assert session.get_one(Q.library.select(id=library_a.id)).sample_name == "Sample_A"
    assert session.get_one(Q.library.select(id=library_b.id)).sample_name == "Sample_B"


def test_relib_sequenced_libraries_are_admin_only(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
    admin_token: str,
):
    seq_request, library_a, library_b = _create_relib_libraries(session, user)
    library_a.status = C.LibraryStatus.SHARED
    session.commit()

    params = {"uuid": str(uuid.uuid4()), "seq_request_id": seq_request.id}
    assert get(client, f"{RELIB_PREFIX}/begin", insider_token, params=params).status_code == 200
    assert_form_invalid(post_form(
        client,
        f"{RELIB_PREFIX}/select-samples",
        {"selected_library_ids": json.dumps([library_a.id, library_b.id])},
        token=insider_token,
        params=params,
    ), "Only admins can edit sequenced libraries")

    # An admin can, and the library takes the new name
    params = _begin_and_select(client, admin_token, seq_request.id, [library_a.id])
    response = post_form(
        client, f"{RELIB_PREFIX}/library-edit-table", _table_payload(_row(library_a, "Sample_A_Admin")),
        token=admin_token, params=params,
    )
    assert_htmx_redirect(response, f"/seq_requests/{seq_request.id}")
    session.expire_all()
    assert session.get_one(Q.library.select(id=library_a.id)).name == "Sample_A_Admin_BULKRNA"


def test_relib_table_rechecks_libraries_sequenced_after_selection(
    client: OpenGSyncTestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    seq_request, library_a, _ = _create_relib_libraries(session, user)
    params = _begin_and_select(client, insider_token, seq_request.id, [library_a.id])
    library_a.status = C.LibraryStatus.SEQUENCED
    session.commit()

    response = post_form(
        client, f"{RELIB_PREFIX}/library-edit-table", _table_payload(_row(library_a, "Sample_A_Late")),
        token=insider_token, params=params,
    )

    assert_form_invalid(response, "Only admins can edit sequenced libraries")
    session.expire_all()
    assert session.get_one(Q.library.select(id=library_a.id)).sample_name == "Sample_A"


def test_relib_selection_is_listed_by_id(client: OpenGSyncTestClient, session: SyncSession, user, insider_token: str):
    """Rows are by library id, not in selection order."""
    seq_request, library_a, library_b = _create_relib_libraries(session, user)
    params = {"uuid": str(uuid.uuid4()), "seq_request_id": seq_request.id}
    get(client, f"{RELIB_PREFIX}/begin", insider_token, params=params)

    response = post_form(
        client, f"{RELIB_PREFIX}/select-samples", {"selected_library_ids": json.dumps([library_b.id, library_a.id])},
        token=insider_token, params=params,
    )

    assert response.status_code == 200, response.text
    assert [row["Library ID"] for row in spreadsheet_records(response)] == [library_a.id, library_b.id]
