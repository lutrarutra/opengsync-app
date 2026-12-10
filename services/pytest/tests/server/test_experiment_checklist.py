"""Experiment checklist: the 'Requests Accepted' step lists the experiment's requests."""

import sqlalchemy as sa
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ..db.create_units import create_experiment, create_library, create_pool, create_protocol, create_seq_request, put_library_in_experiment
from ._http import get, post_form, assert_htmx_redirect


def test_checklist_lists_experiment_seq_requests(
    client: TestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    experiment = create_experiment(session, user, C.ExperimentWorkFlow.NOVASEQ_6K_S4_STD)
    accepted_request = create_seq_request(session, user)
    accepted_request.status = C.SeqRequestStatus.ACCEPTED
    draft_request = create_seq_request(session, user)
    unrelated_request = create_seq_request(session, user)
    for seq_request in (accepted_request, draft_request):
        put_library_in_experiment(session, create_library(session, user, seq_request), experiment)
    create_library(session, user, unrelated_request)
    session.commit()

    response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)

    assert response.status_code == 200
    assert "⚠️ Requests Accepted" in response.text
    assert accepted_request.name in response.text
    assert draft_request.name in response.text
    assert unrelated_request.name not in response.text
    assert response.text.count('class="table-warning"') == 1

    draft_request.status = C.SeqRequestStatus.SAMPLES_RECEIVED
    session.commit()

    response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)

    assert response.status_code == 200
    assert "✅ Requests Accepted" in response.text
    assert 'class="table-warning"' not in response.text


def test_checklist_libraries_indexed_and_index_orientations(
    client: TestClient,
    session: SyncSession,
    user,
    insider_token: str,
):
    experiment = create_experiment(session, user, C.ExperimentWorkFlow.NOVASEQ_6K_S4_STD)
    seq_request = create_seq_request(session, user)
    library = create_library(session, user, seq_request)
    put_library_in_experiment(session, library, experiment)
    session.commit()

    response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)

    assert response.status_code == 200
    assert "⚠️ Check Libraries are Indexed" in response.text
    assert "Libraries without index:" in response.text
    assert "✅ Check Index Orientations" in response.text
    assert f"/index-check/begin?experiment_id={experiment.id}" in response.text

    index = session.save(Q.library_index.create(
        library_id=library.id, name_i7="i7", name_i5=None, sequence_i7="ACGTAGGT", sequence_i5=None,
        index_kit_i7_id=None, index_kit_i5_id=None, orientation=C.BarcodeOrientation.FORWARD_NOT_VALIDATED,
    ), flush=True)
    session.commit()

    response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)

    assert response.status_code == 200
    assert "✅ Check Libraries are Indexed" in response.text
    assert "Libraries without index:" not in response.text
    assert "⚠️ Check Index Orientations" in response.text

    index.orientation = C.BarcodeOrientation.FORWARD
    session.commit()

    response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)

    assert response.status_code == 200
    assert "✅ Check Index Orientations" in response.text


# ── Check Barcode Clashes: required, checked by hand ─────────────────────────

def _barcode_step(client: TestClient, experiment_id: int, action: str, token: str, step: str = "check_barcode_clashes"):
    return post_form(client, f"/htmx/experiments/{experiment_id}/{action}/{step}", {}, token=token, htmx=True)


def _logs(session: SyncSession, experiment_id: int) -> list[models.ChecklistLog]:
    session.expire_all()
    return list(session.execute(
        sa.select(models.ChecklistLog).where(models.ChecklistLog.experiment_id == experiment_id).order_by(models.ChecklistLog.id)
    ).scalars())


def test_barcode_clashes_needs_pools(client: TestClient, session: SyncSession, user, insider_token: str):
    experiment = create_experiment(session, user, C.ExperimentWorkFlow.NOVASEQ_6K_S4_STD)
    session.commit()

    response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)
    assert "❗ Check Barcode Clashes" in response.text
    assert _barcode_step(client, experiment.id, "checklist-check", insider_token).status_code == 400
    assert _logs(session, experiment.id) == []


def test_barcode_clashes_check_and_uncheck(client: TestClient, session: SyncSession, user, insider, insider_token: str):
    experiment = create_experiment(session, user, C.ExperimentWorkFlow.NOVASEQ_6K_S4_STD)
    create_pool(session, user, create_seq_request(session, user)).experiment_id = experiment.id
    session.commit()

    response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)
    assert "⚠️ Check Barcode Clashes" in response.text

    assert_htmx_redirect(_barcode_step(client, experiment.id, "checklist-check", insider_token), f"/experiments/{experiment.id}")
    # Already checked: nothing changes, nothing is logged
    assert_htmx_redirect(_barcode_step(client, experiment.id, "checklist-check", insider_token), f"/experiments/{experiment.id}")

    response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)
    assert "✅ Check Barcode Clashes" in response.text
    assert f"checked by {insider.name}" in response.text
    assert 'data-bs-target="#experiment-check_barcode_clashes-history"' in response.text

    assert_htmx_redirect(_barcode_step(client, experiment.id, "checklist-uncheck", insider_token), f"/experiments/{experiment.id}")

    logs = _logs(session, experiment.id)
    assert [(log.step, log.checked, log.actor_id) for log in logs] == [
        ("check_barcode_clashes", True, insider.id), ("check_barcode_clashes", False, insider.id),
    ]
    assert all(log.checklist_type == C.ChecklistType.EXPERIMENT for log in logs)
    assert session.get_one(Q.experiment.select(id=experiment.id)).get_checklist()["barcode_clashes_checked"] is False


def test_unknown_experiment_step_rejected(client: TestClient, session: SyncSession, user, insider_token: str):
    experiment = create_experiment(session, user, C.ExperimentWorkFlow.NOVASEQ_6K_S4_STD)
    create_pool(session, user, create_seq_request(session, user)).experiment_id = experiment.id
    session.commit()

    for action in ("checklist-check", "checklist-uncheck"):
        assert _barcode_step(client, experiment.id, action, insider_token, step="not_a_step").status_code == 400
    assert _logs(session, experiment.id) == []


def test_experiment_checklist_steps_need_insider(client: TestClient, session: SyncSession, user, user_token: str):
    experiment = create_experiment(session, user, C.ExperimentWorkFlow.NOVASEQ_6K_S4_STD)
    create_pool(session, user, create_seq_request(session, user)).experiment_id = experiment.id
    session.commit()

    assert _barcode_step(client, experiment.id, "checklist-check", user_token).status_code in (401, 403)
    assert _logs(session, experiment.id) == []


def test_checklist_read_structures(client: TestClient, session: SyncSession, user, insider_token: str):
    """Checked iff every library has a read structure; reads longer than the run's cycles are flagged."""
    experiment = create_experiment(session, user, C.ExperimentWorkFlow.NOVASEQ_6K_S4_STD)
    experiment.r1_cycles, experiment.i1_cycles, experiment.i2_cycles, experiment.r2_cycles = 101, 10, 10, 101
    seq_request = create_seq_request(session, user)
    fits, too_long = create_library(session, user, seq_request), create_library(session, user, seq_request)
    for library in (fits, too_long):
        put_library_in_experiment(session, library, experiment)
    session.commit()

    def checklist() -> dict:
        session.expire_all()
        return session.get_one(Q.experiment.select(id=experiment.id)).get_checklist()

    def html() -> str:
        response = get(client, f"/htmx/experiments/{experiment.id}/checklist", insider_token, htmx=True)
        assert response.status_code == 200
        return response.text

    assert checklist()["read_structures_set"] is False
    assert "⚠️ Check Protocols and Read Structures" in html()

    # The protocol's read structure counts
    protocol = create_protocol(session)
    protocol.read_structure = "5M2S94T,10B,10B,5M2S94T"
    fits = session.get_one(Q.library.select(id=fits.id))
    fits.protocol_id = protocol.id
    session.commit()
    assert checklist()["read_structures_set"] is False

    too_long = session.get_one(Q.library.select(id=too_long.id))
    too_long.read_structure = "151T,8B,8B,151T"
    session.commit()

    result = checklist()
    assert result["read_structures_set"] is True
    assert result["read_structure_warnings"] == {too_long.id: ["R1: 151 cycles, run has 101.", "R2: 151 cycles, run has 101."]}
    assert result["read_structure_cycles"][fits.id] == {"r1": 101, "i1": 10, "i2": 10, "r2": 101}
    page = html()
    assert "✅ Check Protocols and Read Structures" in page
    assert "1 library exceeds the run&#39;s cycles" in page or "1 library exceeds the run's cycles" in page
    assert "R1: 151 cycles, run has 101." in page

    # A shorter read is fine
    too_long.read_structure = "51T,8B,8B,51T"
    session.commit()
    assert checklist()["read_structure_warnings"] == {}
