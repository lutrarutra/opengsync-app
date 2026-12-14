"""Prep template download: the submission_layout sheet lists where each library was handed in, row for row with
prep_table, so its plate/plate_well columns can be pasted into prep_table."""
import io

import openpyxl
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, categories as C, models

from ..db.create_units import create_lab_prep, create_library, create_project, create_sample, create_seq_request
from ._http import get


def _download(client: TestClient, lab_prep: models.LabPrep, token: str, direction: str = "rows") -> openpyxl.Workbook:
    response = get(client, f"/htmx/lab_preps/{lab_prep.id}/prep-spreadsheet-template?direction={direction}", token)
    assert response.status_code == 200, response.text
    return openpyxl.load_workbook(io.BytesIO(response.content))


def _records(sheet) -> list[dict]:
    header = [cell.value for cell in sheet[1]]
    return [dict(zip(header, row)) for row in sheet.iter_rows(min_row=2, values_only=True) if row[header.index("library_id")] is not None]


def _layout(rows: list[dict]) -> list[tuple]:
    return [(r["library_id"], r["submitted_as"], r["plate"], r["plate_well"]) for r in rows]


def _prep_library_ids(workbook: openpyxl.Workbook) -> list[int]:
    return [r["library_id"] for r in _records(workbook["prep_table"])]


def _request(session: SyncSession, user, layout_type: C.SubmissionLayoutType) -> models.SeqRequest:
    seq_request = create_seq_request(session, user, submission_type=C.SubmissionType.UNPOOLED_LIBRARIES)
    session.commit()
    session.refresh(seq_request)  # an unloaded enum attribute cannot be compared when it is set
    seq_request.submission_layout_type = layout_type
    return seq_request


def _place(session: SyncSession, seq_request: models.SeqRequest, set_name: str, position: str, **item: int) -> None:
    session.add(models.SampleSubmissionLayout(seq_request_id=seq_request.id, set_name=set_name, position=position, **item))


def _libraries(session: SyncSession, user, seq_request: models.SeqRequest, lab_prep: models.LabPrep, n: int) -> list[models.Library]:
    libraries = [create_library(session, user, seq_request) for _ in range(n)]
    for library in libraries:
        library.lab_prep_id = lab_prep.id
    return libraries


def _sample(session: SyncSession, user, *libraries: models.Library) -> models.Sample:
    sample = create_sample(session, user, create_project(session, user))
    for library in libraries:
        session.add(models.links.SampleLibraryLink(sample_id=sample.id, library_id=library.id))
    return sample


def test_plate_rows_follow_the_wells(client: TestClient, session: SyncSession, insider, insider_token: str):
    lab_prep = create_lab_prep(session, insider)
    seq_request = _request(session, insider, C.SubmissionLayoutType.PLATE)
    a, b, c = _libraries(session, insider, seq_request, lab_prep, 3)
    for library, well in ((a, "B1"), (b, "A2"), (c, "A1")):
        _place(session, seq_request, "", well, library_id=library.id)
    session.commit()

    workbook = _download(client, lab_prep, insider_token)
    assert workbook.sheetnames.index("submission_layout") == workbook.sheetnames.index("prep_table") + 1
    rows = _records(workbook["submission_layout"])
    plate = seq_request.identifier
    assert _layout(rows) == [(c.id, "plate", plate, "A1"), (b.id, "plate", plate, "A2"), (a.id, "plate", plate, "B1")]
    assert [r["request"] for r in rows] == [seq_request.identifier] * 3
    assert not any(r["note"] for r in rows)
    # prep_table lists the libraries in the same order; one plate needs no 'plate' column
    assert _prep_library_ids(workbook) == [c.id, b.id, a.id]
    assert "plate" not in [cell.value for cell in workbook["prep_table"][1]]

    # Down the columns, as the template's plate_well is filled for direction=columns
    workbook = _download(client, lab_prep, insider_token, direction="columns")
    assert _prep_library_ids(workbook) == [c.id, a.id, b.id]
    assert [r["library_id"] for r in _records(workbook["submission_layout"])] == [c.id, a.id, b.id]


def test_several_plates_get_a_plate_column(client: TestClient, session: SyncSession, insider, insider_token: str):
    lab_prep = create_lab_prep(session, insider)
    first = _request(session, insider, C.SubmissionLayoutType.PLATE)
    second = _request(session, insider, C.SubmissionLayoutType.PLATE)
    (a,) = _libraries(session, insider, second, lab_prep, 1)
    b, c = _libraries(session, insider, first, lab_prep, 2)
    # Both requests name a plate the same: the request tells them apart. A name only one request uses is kept as is.
    _place(session, first, "Plate 1", "A1", library_id=b.id)
    _place(session, first, "Plate 2", "A1", library_id=c.id)
    _place(session, second, "Plate 1", "A1", library_id=a.id)
    session.commit()

    workbook = _download(client, lab_prep, insider_token)
    assert _layout(_records(workbook["submission_layout"])) == [
        (b.id, "plate", f"{first.identifier}-Plate 1", "A1"),
        (c.id, "plate", "Plate 2", "A1"),
        (a.id, "plate", f"{second.identifier}-Plate 1", "A1"),
    ]
    headers = [cell.value for cell in workbook["prep_table"][1]]
    assert headers.count("plate") == 1
    assert _prep_library_ids(workbook) == [b.id, c.id, a.id]


def test_tubes_follow_plates_as_entered(client: TestClient, session: SyncSession, insider, insider_token: str):
    lab_prep = create_lab_prep(session, insider)
    tubes = _request(session, insider, C.SubmissionLayoutType.TUBES)
    plate = _request(session, insider, C.SubmissionLayoutType.PLATE)
    no_layout = create_seq_request(session, insider, submission_type=C.SubmissionType.UNPOOLED_LIBRARIES)
    t10, t2 = _libraries(session, insider, tubes, lab_prep, 2)
    (p,) = _libraries(session, insider, plate, lab_prep, 1)
    (n,) = _libraries(session, insider, no_layout, lab_prep, 1)
    _place(session, tubes, "Box 1", "10", library_id=t10.id)
    _place(session, tubes, "Box 1", "2", library_id=t2.id)
    _place(session, plate, "", "H12", library_id=p.id)
    session.commit()

    workbook = _download(client, lab_prep, insider_token)
    rows = _records(workbook["submission_layout"])
    assert _layout(rows) == [
        (p.id, "plate", plate.identifier, "H12"),
        (t2.id, "tubes", "Box 1", "2"),
        (t10.id, "tubes", "Box 1", "10"),
        (n.id, None, None, None),
    ]
    assert _prep_library_ids(workbook) == [p.id, t2.id, t10.id, n.id]
    # One plate (tube sets are not plates): no 'plate' column
    assert "plate" not in [cell.value for cell in workbook["prep_table"][1]]


def test_libraries_placed_by_their_samples(client: TestClient, session: SyncSession, insider, insider_token: str):
    lab_prep = create_lab_prep(session, insider)
    seq_request = _request(session, insider, C.SubmissionLayoutType.PLATE)
    muxed, gex, adt, single = _libraries(session, insider, seq_request, lab_prep, 4)
    s1, s2 = _sample(session, insider, muxed), _sample(session, insider, muxed)
    rejected = _sample(session, insider, muxed)
    rejected.status = C.SampleStatus.REJECTED
    shared = _sample(session, insider, gex, adt)
    own = _sample(session, insider, single)
    for sample, well in ((s2, "A2"), (s1, "A1"), (rejected, "A3"), (shared, "B1"), (own, "C1")):
        _place(session, seq_request, "", well, sample_id=sample.id)
    session.commit()

    rows = {r["library_id"]: r for r in _records(_download(client, lab_prep, insider_token)["submission_layout"])}
    # A muxed library lists its samples' wells (rejected samples left out) and has to be given one well by hand
    assert rows[muxed.id]["plate_well"] == "A1;A2"
    assert "several wells" in rows[muxed.id]["note"]
    # Two libraries of one sample share its well, which the prep plate cannot
    assert rows[gex.id]["plate_well"] == rows[adt.id]["plate_well"] == "B1"
    assert "shared" in rows[gex.id]["note"] and "shared" in rows[adt.id]["note"]
    assert rows[single.id]["plate_well"] == "C1" and rows[single.id]["note"] is None
