"""Placeholders for unknown enum ids (ExtendedEnum.from_db) must not loosen input validation in the backend.

Rows with an id this version does not know still render, but routes and forms keep rejecting that id as input,
also after a placeholder for it was created by a DB read in the same process.
"""
import importlib
import json

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, categories as C, queries as Q
from opengsync_db.transitions import entities
from opengsync_db.transitions.sql import record_bulk_status_change
extended_enum_module = importlib.import_module("opengsync_db.categories.ExtendedEnum")  # the package exports the class under the same name

from ..db.create_units import create_sequencer, create_user, create_seq_request, create_pool
from ._http import assert_form_invalid, get, post_form

UNKNOWN = 99


@pytest.fixture(autouse=True)
def _fresh_placeholder_cache():
    extended_enum_module._UNKNOWN_MEMBERS.clear()
    yield
    extended_enum_module._UNKNOWN_MEMBERS.clear()


@pytest.mark.parametrize("with_placeholder", [False, True])
def test_parse_enum_id_rejects_unknown_ids(client: TestClient, user_token: str, with_placeholder: bool):
    if with_placeholder:
        assert C.KitType.from_db(UNKNOWN).is_unknown
    assert get(client, f"/htmx/kits/search-kits?kit_type={UNKNOWN}", user_token).status_code == 400
    assert get(client, f"/htmx/kits/search-kits?kit_type_in={json.dumps([UNKNOWN])}", user_token).status_code == 400
    # known ids still work
    assert get(client, f"/htmx/kits/search-kits?kit_type={C.KitType.as_list()[0].id}", user_token).status_code == 200


def _assert_rejected(send) -> None:
    """SequencerForm does not check the model against its choices: SequencerModel.get() raises (500), as it did
    before placeholders existed. A form error (202) would be fine too, what matters is that the id is refused."""
    try:
        response = send()
    except ValueError as e:
        assert "is not a valid SequencerModel" in str(e)
    else:
        assert_form_invalid(response)


def _set_unknown_model(session: SyncSession) -> int:
    sequencer = create_sequencer(session)
    session.execute(sa.text("UPDATE sequencer SET model_id = :m WHERE id = :id"), {"m": UNKNOWN, "id": sequencer.id})
    session.commit()
    session.expire_all()
    return sequencer.id


@pytest.mark.parametrize("with_placeholder", [False, True])
def test_form_rejects_unknown_id(client: TestClient, session: SyncSession, insider_token: str, with_placeholder: bool):
    if with_placeholder:
        _set_unknown_model(session)
        assert C.SequencerModel.from_db(UNKNOWN).is_unknown
    payload = {"name": "UnknownModel", "model": str(UNKNOWN), "ip_address": ""}
    _assert_rejected(lambda: post_form(client, "/htmx/sequencers/create", payload, token=insider_token))
    session.expire_all()
    assert session.first(Q.sequencer.select(name="UnknownModel")) is None


def test_row_with_unknown_id_renders_but_cannot_be_resubmitted(client: TestClient, session: SyncSession, insider_token: str):
    sequencer_id = _set_unknown_model(session)
    name = session.get_one(Q.sequencer.select(id=sequencer_id)).name

    response = get(client, f"/htmx/sequencers/{sequencer_id}/edit", insider_token)
    assert response.status_code == 200
    assert name in response.text

    # submitting the unknown model back is refused like any other unknown id, and the row is left alone
    _assert_rejected(lambda: post_form(client, f"/htmx/sequencers/{sequencer_id}/edit", {"name": "Changed", "model": str(UNKNOWN), "ip_address": ""}, token=insider_token))
    session.expire_all()
    assert session.execute(sa.text("SELECT name, model_id FROM sequencer WHERE id = :id"), {"id": sequencer_id}).one() == (name, UNKNOWN)

    # choosing a known model works
    response = post_form(client, f"/htmx/sequencers/{sequencer_id}/edit", {"name": "Changed", "model": str(C.SequencerModel.NOVA_SEQ_6000.id), "ip_address": ""}, token=insider_token)
    assert response.status_code == 204
    session.expire_all()
    assert session.get_one(Q.sequencer.select(id=sequencer_id)).model is C.SequencerModel.NOVA_SEQ_6000


def test_pool_page_with_unknown_status_renders(client: TestClient, session: SyncSession, insider_token: str):
    user = create_user(session)
    pool = create_pool(session, user, create_seq_request(session, user))
    session.flush()
    # as a newer version would: set the status and record its history
    record_bulk_status_change(
        session.connection(), entities.POOL, "t.id = :id", UNKNOWN, "test.unknown_status", "status from a newer version",
        params={"id": pool.id},
    )
    session.commit()
    assert session.execute(sa.text("SELECT status_id FROM pool WHERE id = :id"), {"id": pool.id}).scalar() == UNKNOWN

    # the page renders (the status bar names known statuses only and falls back to the progress bar)
    response = get(client, f"/pools/{pool.id}", insider_token)
    assert response.status_code == 200
    assert pool.name in response.text

    # the table lists the pool with the placeholder's label
    response = get(client, "/htmx/pools/render-table-page", insider_token, htmx=True)
    assert response.status_code == 200
    assert pool.name in response.text
    assert f"Unknown ({UNKNOWN})" in response.text
