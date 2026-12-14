"""QC lab preps (service QC): naming, adding/removing libraries, completion and request finishing.

A QC prep takes only libraries of QC-only requests. Adding them sets QC_PENDING, completing the prep sets
QC_COMPLETED or QC_FAILED (the libraries ticked as failed), and a QC-only request becomes FINISHED once none
of its libraries needs QC any more.
"""

import json
import re

import sqlalchemy as sa

from fastapi.testclient import TestClient

from opengsync_db import SyncSession, models, queries as Q, categories as C

from ..db.create_units import create_seq_request, create_library
from ._http import assert_flash, assert_form_invalid, assert_htmx_redirect, delete, get, post_form

CREATE = "/htmx/lab_preps/create"
ADD = "/htmx/actions/library-prep/{lab_prep_id}"


def _prep(
    session: SyncSession, user: models.User, *, qc: bool = True,
    checklist_type: C.LabChecklistType = C.LabChecklistType.RNA_SEQ, number: int = 1,
) -> models.LabPrep:
    service_type = C.ServiceType.QC if qc else C.ServiceType.BULK_RNA_SEQ
    prep = session.save(Q.lab_prep.create(
        name=f"{models.LabPrep.prefix_for(checklist_type, service_type)}{number:04d}",
        creator=user, number=number, checklist_type=checklist_type, service_type=service_type,
    ), flush=True)
    session.commit()
    return prep


def _library(
    session: SyncSession, user: models.User, seq_request: models.SeqRequest,
    status: C.LibraryStatus = C.LibraryStatus.STORED, *, stored: bool = True,
) -> models.Library:
    library = create_library(session, user, seq_request)
    library.status = status
    if stored:
        library.timestamp_stored_utc = sa.func.now()
    session.commit()
    return library


def _qc_request(session: SyncSession, user: models.User, status=C.SeqRequestStatus.SAMPLES_RECEIVED) -> models.SeqRequest:
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.QC_ONLY)
    seq_request.status = status
    session.commit()
    return seq_request


def _in_prep(session: SyncSession, prep: models.LabPrep, *libraries: models.Library, status=C.LibraryStatus.QC_PENDING) -> None:
    for library in libraries:
        library.lab_prep_id = prep.id
        library.status = status
    session.commit()


def _upload_prep_file(session: SyncSession, prep: models.LabPrep, user: models.User) -> None:
    session.save(Q.media_file.create(
        name=f"{prep.name}_prep", type=C.MediaFileType.LIBRARY_PREP_FILE, uploader_id=user.id,
        extension=".xlsx", size_bytes=1, lab_prep_id=prep.id,
    ), flush=True)
    session.commit()


def _reload(session: SyncSession, obj):
    session.expire_all()
    return session.get(type(obj), obj.id)


# ── Service type ────────────────────────────────────────────────────────────


def test_qc_service_is_not_offered_for_libraries():
    assert C.ServiceType.QC.prep_only
    assert C.ServiceType.QC.id not in dict(C.ServiceType.library_selectable())
    assert C.ServiceType.QC not in C.ServiceType.library_services()
    assert C.ServiceType.QC.id in dict(C.ServiceType.as_selectable())


# ── Naming ──────────────────────────────────────────────────────────────────


def _create(client: TestClient, token: str, service_type: C.ServiceType, checklist_type: C.LabChecklistType):
    return post_form(client, CREATE, {
        "checklist_type": str(checklist_type.id), "service_type": str(service_type.id), "name": "",
    }, token=token)


def _names(session: SyncSession) -> list[str]:
    session.expire_all()
    return [p.name for p in session.execute(sa.select(models.LabPrep).order_by(models.LabPrep.id)).scalars()]


def test_qc_preps_are_numbered_with_their_own_prefix(client: TestClient, session: SyncSession, insider_token: str):
    for service, checklist in (
        (C.ServiceType.QC, C.LabChecklistType.RNA_SEQ),
        (C.ServiceType.QC, C.LabChecklistType.WGS),
        (C.ServiceType.BULK_RNA_SEQ, C.LabChecklistType.RNA_SEQ),
        (C.ServiceType.QC, C.LabChecklistType.CUSTOM),
    ):
        assert_htmx_redirect(_create(client, insider_token, service, checklist), "/lab_preps/")

    # A QC prep with checklist RNA does not advance the R counter, and the QC counter spans checklists
    assert _names(session) == ["QC0001", "QC0002", "R0001", "QC0003"]
    preps = session.execute(sa.select(models.LabPrep).order_by(models.LabPrep.id)).scalars().all()
    assert [p.identifier for p in preps] == ["QC0001", "QC0002", "R0001", "QC0003"]
    assert [p.is_qc for p in preps] == [True, True, False, True]


def test_edit_cannot_change_service_to_or_from_qc(client: TestClient, session: SyncSession, insider, insider_token: str):
    qc_prep = _prep(session, insider)
    rna_prep = _prep(session, insider, qc=False)

    for prep, service in ((qc_prep, C.ServiceType.BULK_RNA_SEQ), (rna_prep, C.ServiceType.QC)):
        response = post_form(client, f"/htmx/lab_preps/{prep.id}/edit", {
            "checklist_type": str(prep.checklist_type.id), "service_type": str(service.id), "name": prep.name,
        }, token=insider_token)
        assert_form_invalid(response, contains="Cannot change a prep to or from QC")

    assert _reload(session, qc_prep).service_type == C.ServiceType.QC
    assert _reload(session, rna_prep).service_type == C.ServiceType.BULK_RNA_SEQ


# ── Adding libraries ────────────────────────────────────────────────────────


def test_qc_prep_picker_shows_stored_qc_only_libraries_by_default(client: TestClient, session: SyncSession, insider, insider_token: str):
    prep = _prep(session, insider, checklist_type=C.LabChecklistType.CUSTOM)

    response = get(client, ADD.format(lab_prep_id=prep.id), insider_token)

    assert response.status_code == 200
    assert "qc_only=true" in response.text
    assert f"status_in={C.LibraryStatus.STORED.id}" in response.text.replace("%5B", "").replace("%5D", "")


def test_normal_prep_picker_hides_qc_only_libraries(client: TestClient, session: SyncSession, insider, insider_token: str):
    prep = _prep(session, insider, qc=False, checklist_type=C.LabChecklistType.CUSTOM)

    response = get(client, ADD.format(lab_prep_id=prep.id), insider_token)

    assert response.status_code == 200
    assert "qc_only=false" in response.text


def test_library_table_qc_only_filter(client: TestClient, session: SyncSession, user, insider_token: str):
    qc_library = _library(session, user, _qc_request(session, user))
    other = _library(session, user, create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES))

    def ids(qc_only: str) -> set[int]:
        response = get(client, "/htmx/libraries/render-table-page", insider_token, params={"qc_only": qc_only, "browse": "library-prep"})
        assert response.status_code == 200
        return {lib.id for lib in (qc_library, other) if f'id="library-row-{lib.id}"' in response.text}

    assert ids("true") == {qc_library.id}
    assert ids("false") == {other.id}


def test_qc_prep_adds_stored_accepted_and_draft_qc_libraries_as_qc_pending(
    client: TestClient, session: SyncSession, user, insider_token: str,
):
    prep = _prep(session, user)
    seq_request = _qc_request(session, user, C.SeqRequestStatus.ACCEPTED)
    libraries = [
        _library(session, user, seq_request, C.LibraryStatus.STORED),
        _library(session, user, seq_request, C.LibraryStatus.ACCEPTED, stored=False),
        _library(session, user, seq_request, C.LibraryStatus.DRAFT, stored=False),
    ]

    response = post_form(client, ADD.format(lab_prep_id=prep.id), {
        "selected_library_ids": json.dumps([lib.id for lib in libraries]),
    }, token=insider_token)

    assert_htmx_redirect(response, f"/lab_preps/{prep.id}")
    for library in libraries:
        library = _reload(session, library)
        assert (library.lab_prep_id, library.status) == (prep.id, C.LibraryStatus.QC_PENDING)


def test_qc_prep_rejects_libraries_of_other_requests(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    library = _library(session, user, create_seq_request(session, user, submission_type=C.SubmissionType.RAW_SAMPLES), C.LibraryStatus.ACCEPTED)

    response = post_form(client, ADD.format(lab_prep_id=prep.id), {"selected_library_ids": json.dumps([library.id])}, token=insider_token)

    assert_form_invalid(response, contains="is not from a QC-only request")
    assert (_reload(session, library).lab_prep_id, _reload(session, library).status) == (None, C.LibraryStatus.ACCEPTED)


def test_qc_prep_rejects_libraries_in_another_prep_or_past_qc(client: TestClient, session: SyncSession, user, insider_token: str):
    prep, other_prep = _prep(session, user, number=1), _prep(session, user, number=2)
    seq_request = _qc_request(session, user)
    in_other = _library(session, user, seq_request)
    _in_prep(session, other_prep, in_other)
    completed = _library(session, user, seq_request, C.LibraryStatus.QC_COMPLETED)

    for library, message in ((in_other, "is already in another prep"), (completed, "cannot be added to a QC prep")):
        response = post_form(client, ADD.format(lab_prep_id=prep.id), {"selected_library_ids": json.dumps([library.id])}, token=insider_token)
        assert_form_invalid(response, contains=message)


def test_normal_prep_rejects_qc_only_libraries(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user, qc=False, checklist_type=C.LabChecklistType.CUSTOM)
    library = _library(session, user, _qc_request(session, user, C.SeqRequestStatus.ACCEPTED), C.LibraryStatus.ACCEPTED, stored=False)

    response = post_form(client, ADD.format(lab_prep_id=prep.id), {"selected_library_ids": json.dumps([library.id])}, token=insider_token)

    assert_form_invalid(response, contains="can only be added to a QC prep")
    assert _reload(session, library).status == C.LibraryStatus.ACCEPTED


# ── Removing libraries / deleting the prep ──────────────────────────────────


def test_remove_library_from_qc_prep_reverts_to_stored_or_accepted(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    seq_request = _qc_request(session, user)
    received = _library(session, user, seq_request)
    not_received = _library(session, user, seq_request, stored=False)
    _in_prep(session, prep, received, not_received)

    for library in (received, not_received):
        response = delete(client, f"/htmx/lab_preps/{prep.id}/remove-library?library_id={library.id}", insider_token, htmx=True)
        assert response.status_code in (200, 204), response.text

    assert (_reload(session, received).lab_prep_id, _reload(session, received).status) == (None, C.LibraryStatus.STORED)
    assert (_reload(session, not_received).lab_prep_id, _reload(session, not_received).status) == (None, C.LibraryStatus.ACCEPTED)


def test_remove_qc_failed_library_from_qc_prep_reverts_to_stored(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    library = _library(session, user, _qc_request(session, user))
    _in_prep(session, prep, library, status=C.LibraryStatus.QC_FAILED)  # marked 'x' in the prep table

    response = delete(client, f"/htmx/lab_preps/{prep.id}/remove-library?library_id={library.id}", insider_token, htmx=True)

    assert response.status_code in (200, 204), response.text
    assert (_reload(session, library).lab_prep_id, _reload(session, library).status) == (None, C.LibraryStatus.STORED)


def test_delete_qc_prep_reverts_its_libraries(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    library = _library(session, user, _qc_request(session, user))
    _in_prep(session, prep, library)

    prep_id = prep.id
    response = delete(client, f"/htmx/lab_preps/{prep_id}/delete", insider_token, htmx=True)

    assert_htmx_redirect(response, "/lab_preps")
    session.expunge(prep)
    assert session.get(models.LabPrep, prep_id) is None
    assert (_reload(session, library).lab_prep_id, _reload(session, library).status) == (None, C.LibraryStatus.STORED)


# ── Checklist ───────────────────────────────────────────────────────────────


def test_qc_checklist_has_three_steps(session: SyncSession, user):
    prep = _prep(session, user)
    assert prep.get_checklist() == {"libraries_added": False, "prep_table_submitted": None, "lab_prep_completed": None}

    _in_prep(session, prep, _library(session, user, _qc_request(session, user)))
    prep = _reload(session, prep)
    assert prep.get_checklist() == {"libraries_added": True, "prep_table_submitted": False, "lab_prep_completed": None}

    _upload_prep_file(session, prep, user)
    prep = _reload(session, prep)
    assert prep.get_checklist() == {"libraries_added": True, "prep_table_submitted": True, "lab_prep_completed": False}


def test_qc_prep_page_and_checklist_render(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    _in_prep(session, prep, _library(session, user, _qc_request(session, user)))

    page = get(client, f"/lab_preps/{prep.id}", insider_token)
    assert page.status_code == 200, page.text

    checklist = get(client, f"/htmx/lab_preps/{prep.id}/checklist", insider_token, htmx=True)
    assert checklist.status_code == 200, checklist.text
    assert "Add Libraries to the Prep" in checklist.text
    assert "Submit Prep-Table" in checklist.text
    assert "Complete Lab Prep" in checklist.text
    for hidden in ("Index Libraries", "Pool Libraries", "Select Library Protocols", "Reject Samples"):
        assert hidden not in checklist.text


def test_qc_checklist_ticks_libraries_marked_failed(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    seq_request = _qc_request(session, user)
    pending, failed = _library(session, user, seq_request), _library(session, user, seq_request)
    _in_prep(session, prep, pending)
    _in_prep(session, prep, failed, status=C.LibraryStatus.QC_FAILED)
    _upload_prep_file(session, prep, user)

    checklist = get(client, f"/htmx/lab_preps/{prep.id}/checklist", insider_token, htmx=True)

    assert checklist.status_code == 200, checklist.text
    assert 'hx-include="#qc-results"' in checklist.text
    boxes = {
        int(library_id): "checked" in tag
        for tag, library_id in re.findall(r'(<input[^>]*name="qc_failed_(\d+)"[^>]*>)', checklist.text)
    }
    assert boxes == {pending.id: False, failed.id: True}


# ── Completing ──────────────────────────────────────────────────────────────


def _complete(client: TestClient, prep: models.LabPrep, token: str, failed: tuple[models.Library, ...] = ()):
    data = {f"qc_failed_{library.id}": "1" for library in failed}
    return post_form(client, f"/htmx/lab_preps/{prep.id}/complete", data, token=token, htmx=True)


def test_completing_qc_prep_requires_prep_table(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    library = _library(session, user, _qc_request(session, user))
    _in_prep(session, prep, library)

    assert _complete(client, prep, insider_token).status_code == 400
    assert _reload(session, prep).status == C.PrepStatus.PREPARING
    assert _reload(session, library).status == C.LibraryStatus.QC_PENDING


def test_completing_qc_prep_completes_libraries_and_finishes_request(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    seq_request = _qc_request(session, user)
    pending = _library(session, user, seq_request)
    failed = _library(session, user, seq_request)
    dropped = _library(session, user, seq_request)
    _in_prep(session, prep, pending, failed)
    _in_prep(session, prep, dropped, status=C.LibraryStatus.FAILED)  # failed before QC_FAILED existed
    _upload_prep_file(session, prep, user)

    response = _complete(client, prep, insider_token, failed=(failed,))

    assert_htmx_redirect(response, f"/lab_preps/{prep.id}")
    assert_flash(response, "QC prep completed! 1 library(ies) failed QC.", category="success")
    assert _reload(session, prep).status == C.PrepStatus.COMPLETED
    assert _reload(session, pending).status == C.LibraryStatus.QC_COMPLETED
    assert _reload(session, failed).status == C.LibraryStatus.QC_FAILED
    assert _reload(session, dropped).status == C.LibraryStatus.FAILED
    seq_request = _reload(session, seq_request)
    assert seq_request.status == C.SeqRequestStatus.FINISHED
    assert seq_request.timestamp_finished_utc is not None


def test_completion_form_decides_libraries_marked_in_prep_table(client: TestClient, session: SyncSession, user, insider_token: str):
    """The ticked ids are the whole result: an 'x' from the prep table that was unticked passes."""
    prep = _prep(session, user)
    seq_request = _qc_request(session, user)
    kept, unticked = _library(session, user, seq_request), _library(session, user, seq_request)
    _in_prep(session, prep, kept, unticked, status=C.LibraryStatus.QC_FAILED)
    _upload_prep_file(session, prep, user)

    assert_htmx_redirect(_complete(client, prep, insider_token, failed=(kept,)), f"/lab_preps/{prep.id}")

    assert _reload(session, kept).status == C.LibraryStatus.QC_FAILED
    assert _reload(session, unticked).status == C.LibraryStatus.QC_COMPLETED


def test_only_libraries_awaiting_qc_in_the_prep_can_fail(client: TestClient, session: SyncSession, user, insider_token: str):
    prep = _prep(session, user)
    seq_request = _qc_request(session, user)
    here, outside = _library(session, user, seq_request), _library(session, user, seq_request)
    _in_prep(session, prep, here)
    _upload_prep_file(session, prep, user)

    assert _complete(client, prep, insider_token, failed=(outside,)).status_code == 400

    assert _reload(session, prep).status == C.PrepStatus.PREPARING
    assert _reload(session, here).status == C.LibraryStatus.QC_PENDING
    assert _reload(session, outside).status == C.LibraryStatus.STORED


def test_request_with_libraries_still_pending_is_not_finished(client: TestClient, session: SyncSession, user, insider_token: str):
    prep, other_prep = _prep(session, user, number=1), _prep(session, user, number=2)
    seq_request = _qc_request(session, user)
    here, elsewhere, not_added = (_library(session, user, seq_request) for _ in range(3))
    _in_prep(session, prep, here)
    _in_prep(session, other_prep, elsewhere)
    _upload_prep_file(session, prep, user)

    assert_htmx_redirect(_complete(client, prep, insider_token), f"/lab_preps/{prep.id}")

    assert _reload(session, here).status == C.LibraryStatus.QC_COMPLETED
    assert _reload(session, elsewhere).status == C.LibraryStatus.QC_PENDING
    assert _reload(session, not_added).status == C.LibraryStatus.STORED
    assert _reload(session, seq_request).status == C.SeqRequestStatus.SAMPLES_RECEIVED


def test_completing_normal_prep_does_not_prepare_qc_only_request(client: TestClient, session: SyncSession, user, insider_token: str):
    """Normal preps cannot take QC-only libraries any more; completion skips such requests anyway."""
    prep = _prep(session, user, qc=False)
    seq_request = _qc_request(session, user)
    _in_prep(session, prep, _library(session, user, seq_request))

    assert_htmx_redirect(_complete(client, prep, insider_token), f"/lab_preps/{prep.id}")

    assert _reload(session, seq_request).status == C.SeqRequestStatus.SAMPLES_RECEIVED


def test_uncompleting_qc_prep_reopens_libraries_and_request(client: TestClient, session: SyncSession, user, insider_token: str, admin_token: str):
    prep = _prep(session, user)
    seq_request = _qc_request(session, user)
    library = _library(session, user, seq_request)
    _in_prep(session, prep, library)
    _upload_prep_file(session, prep, user)
    assert_htmx_redirect(_complete(client, prep, insider_token), f"/lab_preps/{prep.id}")
    assert _reload(session, seq_request).status == C.SeqRequestStatus.FINISHED

    response = post_form(client, f"/htmx/lab_preps/{prep.id}/uncomplete", {}, token=admin_token, htmx=True)

    assert_htmx_redirect(response, f"/lab_preps/{prep.id}")
    assert _reload(session, prep).status == C.PrepStatus.PREPARING
    assert _reload(session, library).status == C.LibraryStatus.QC_PENDING
    seq_request = _reload(session, seq_request)
    assert seq_request.status == C.SeqRequestStatus.SAMPLES_RECEIVED
    assert seq_request.timestamp_finished_utc is None


def test_uncompleting_qc_prep_keeps_qc_failed(client: TestClient, session: SyncSession, user, insider_token: str, admin_token: str):
    prep = _prep(session, user)
    seq_request = _qc_request(session, user)
    passed, failed = _library(session, user, seq_request), _library(session, user, seq_request)
    _in_prep(session, prep, passed, failed)
    _upload_prep_file(session, prep, user)
    assert_htmx_redirect(_complete(client, prep, insider_token, failed=(failed,)), f"/lab_preps/{prep.id}")

    response = post_form(client, f"/htmx/lab_preps/{prep.id}/uncomplete", {}, token=admin_token, htmx=True)

    assert_htmx_redirect(response, f"/lab_preps/{prep.id}")
    assert _reload(session, passed).status == C.LibraryStatus.QC_PENDING
    assert _reload(session, failed).status == C.LibraryStatus.QC_FAILED
    assert _reload(session, seq_request).status == C.SeqRequestStatus.SAMPLES_RECEIVED
