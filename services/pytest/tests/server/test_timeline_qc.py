"""Timeline with QC preps: QC preps (any checklist type) have a group of their own in the Preps view, and a QC-only
request finished by its QC prep shows "QC completed" (relevant for projects) instead of "Request finished"."""

import datetime as dt

from fastapi.testclient import TestClient

from opengsync_db import SyncSession, actions, models, queries as Q, categories as C

from ..db.create_units import create_library, create_seq_request
from ._http import get


def _prep(session: SyncSession, user: models.User, qc: bool, number: int) -> models.LabPrep:
    checklist_type = C.LabChecklistType.RNA_SEQ
    service_type = C.ServiceType.QC if qc else C.ServiceType.BULK_RNA_SEQ
    prep = session.save(Q.lab_prep.create(
        name=f"{models.LabPrep.prefix_for(checklist_type, service_type)}{number:04d}",
        creator=user, number=number, checklist_type=checklist_type, service_type=service_type,
    ), flush=True)
    # a file uploaded today: activity, so the prep is not Stale
    session.save(Q.media_file.create(
        name=f"{prep.name}_prep", type=C.MediaFileType.LIBRARY_PREP_FILE, uploader_id=user.id,
        extension=".xlsx", size_bytes=1, lab_prep_id=prep.id,
    ), flush=True)
    return prep


def _rows(answer: dict) -> dict[str, list[str]]:
    """Row titles by group id."""
    return {group["id"]: [row["title"] for row in group["rows"]] for group in answer["groups"]}


def test_qc_preps_have_a_group_of_their_own(client: TestClient, session: SyncSession, insider, insider_token: str):
    qc, rna = _prep(session, insider, qc=True, number=1), _prep(session, insider, qc=False, number=1)
    session.commit()
    today = dt.date.today()

    response = get(client, "/timeline/data", insider_token, params={
        "start": (today - dt.timedelta(days=30)).isoformat(), "end": (today + dt.timedelta(days=30)).isoformat(), "view": "preps",
    })

    assert response.status_code == 200, response.text
    rows = _rows(response.json())
    assert rows["prep-qc"] == [qc.name]
    assert rows[f"prep-type-{C.LabChecklistType.RNA_SEQ.id}"] == [rna.name]
    group = next(g for g in response.json()["groups"] if g["id"] == "prep-qc")
    assert group["title"] == C.ServiceType.QC.label


def test_qc_only_request_finished_by_its_qc_prep_shows_qc_completed(client: TestClient, session: SyncSession, insider, insider_token: str):
    request = create_seq_request(session, insider, submission_type=C.SubmissionType.QC_ONLY)
    request.status = C.SeqRequestStatus.SAMPLES_RECEIVED
    library = create_library(session, insider, request)
    library.status = C.LibraryStatus.STORED
    prep = _prep(session, insider, qc=True, number=2)
    session.commit()
    actions.add_libraries_to_prep(session, lab_prep=prep, libraries=[library])
    actions.complete_qc_prep(session, prep)
    session.commit()
    session.expire_all()
    assert session.get_one(Q.seq_request.select(id=request.id)).status == C.SeqRequestStatus.FINISHED

    response = get(client, "/timeline/show", insider_token, params={"refs": f"request:{request.id}"})

    assert response.status_code == 200, response.text
    kinds = {event["kind"] for group in response.json()["groups"] for row in group["rows"] for event in row["events"]}
    assert "qc_completed" in kinds
    assert "finished" not in kinds


def test_qc_completed_is_relevant_for_projects_only():
    from server.core.timeline import EVENT_TYPES

    assert EVENT_TYPES["qc_completed"].relevant == ("projects",)
    assert "projects" not in EVENT_TYPES["finished"].relevant
