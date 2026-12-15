"""LibraryAnnotationWorkflow: libraries an insider adds to a pooled-library request after it was submitted.

Submit, accept and store move the libraries and pools already in the request; libraries added later
miss those steps. They are created with the statuses the request implies instead of DRAFT, so the
project and request workers do not treat a stored pool's libraries as drafts.
"""

import pytest

from opengsync_db import SyncSession, queries as Q, categories as C

from ....db.create_units import create_seq_request
from ._workflow import AnnotationWorkflow, HUMAN, BARCODE_COLUMNS, pool_mapping, libraries_by_name, spreadsheet

RQ, LB, PL, PJ = C.SeqRequestStatus, C.LibraryStatus, C.PoolStatus, C.ProjectStatus
L = C.LibraryType


def _complete_pooled(client, token: str, seq_request_id: int, title: str) -> list[str]:
    wf = AnnotationWorkflow(client, token, seq_request_id)
    wf.begin()
    wf.project(title)
    samples = ["Late_1", "Late_2"]
    wf.samples([[s, HUMAN] for s in samples])
    wf.attributes(samples)
    wf.service(C.ServiceType.BULK_RNA_SEQ, next_step="pooled-library-annotation")
    libs = [f"{s}_{L.BULK_RNA_SEQ.identifier}" for s in samples]
    wf.post("pooled-library-annotation", spreadsheet(["Library Name", "Pool"], [[lib, "Late_Pool"] for lib in libs]), next_step="pool-mapping")
    wf.post("pool-mapping", pool_mapping(["Late_Pool"]), next_step="barcode-input")
    wf.post("barcode-input", spreadsheet(BARCODE_COLUMNS, [
        [libs[0], "", "", "", "ACGTACGTAC", "", "", ""],
        [libs[1], "", "", "", "TGCATGCATG", "", "", ""],
    ]), next_step="barcode-match")
    wf.post("barcode-match", {"i7_kit": "0", "i7_option": "forward", "i7_primer": "AATGATACGGCGACCACCGA"}, next_step="library-protocol-annotation")
    wf.protocols()
    wf.complete()
    return libs


@pytest.mark.parametrize("request_status, library_status, pool_status, project_status", [
    (RQ.DRAFT, LB.DRAFT, PL.DRAFT, PJ.DRAFT),
    (RQ.SUBMITTED, LB.SUBMITTED, PL.SUBMITTED, PJ.DRAFT),
    (RQ.ACCEPTED, LB.POOLED, PL.ACCEPTED, PJ.PROCESSING),
    (RQ.PREPARED, LB.POOLED, PL.STORED, PJ.PROCESSING),
    (RQ.DATA_PROCESSING, LB.POOLED, PL.STORED, PJ.PROCESSING),
    (RQ.FINISHED, LB.POOLED, PL.STORED, PJ.PROCESSING),
    (RQ.ARCHIVED, LB.DRAFT, PL.DRAFT, PJ.DRAFT),
])
def test_added_libraries_match_request_status(
    client, session: SyncSession, user, insider_token, request_status, library_status, pool_status, project_status,
):
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.POOLED_LIBRARIES)
    seq_request.status = request_status
    session.save(seq_request)
    session.commit()

    title = f"Added after {request_status.name}"
    libs = _complete_pooled(client, insider_token, seq_request.id, title)

    session.expire_all()
    libraries = libraries_by_name(session, seq_request.id)
    assert set(libraries) == set(libs)
    assert {library.status for library in libraries.values()} == {library_status}
    stored = pool_status == PL.STORED
    assert all((library.timestamp_stored_utc is not None) == stored for library in libraries.values())

    pools = session.get_all(Q.pool.select(seq_request_id=seq_request.id), limit=None)
    assert [pool.status for pool in pools] == [pool_status]
    assert (pools[0].timestamp_stored_utc is not None) == stored

    project = session.get_one(Q.project.select(title=title))
    assert project.status == project_status
    session.refresh(seq_request)
    assert seq_request.status == request_status
