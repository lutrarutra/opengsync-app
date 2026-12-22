"""Cancelling libraries: what happens to their requests and projects (transitions.settle, actions.cancel_libraries)."""
import pytest
import sqlalchemy as sa

from opengsync_db import SyncSession, actions, exceptions, models
from opengsync_db.categories import LibraryStatus as LB, OperationKind, ProjectStatus as PJ, SeqRequestStatus as RQ

from ..create_units import create_library, create_project, create_sample, create_seq_request, create_user


def _setup(session: SyncSession, *statuses: LB, request: RQ = RQ.PREPARED, project: PJ = PJ.PROCESSING):
    """A request with one library per status, each with a sample of the same project."""
    session.info["transitions.mode"] = "record"
    user = create_user(session)
    seq_request, proj = create_seq_request(session, user), create_project(session, user)
    seq_request.status, proj.status = request, project
    libraries = []
    for status in statuses:
        library = create_library(session, user, seq_request)
        library.status = status
        actions.link_sample_library(session, create_sample(session, user, proj).id, library.id)
        libraries.append(library)
    session.commit()
    session.info["transitions.mode"] = "strict"  # every change must be declared
    return user, seq_request, proj, libraries


@pytest.mark.parametrize("others, cancel_as, request_before, request_after, project_after", [
    # every library cancelled: request archived
    ([], LB.REJECTED, RQ.PREPARED, RQ.ARCHIVED, PJ.PROCESSING),
    ([LB.FAILED, LB.REJECTED], LB.FAILED, RQ.PREPARED, RQ.ARCHIVED, PJ.PROCESSING),
    ([LB.ARCHIVED], LB.REJECTED, RQ.FINISHED, RQ.ARCHIVED, PJ.SEQUENCED),
    ([], LB.ARCHIVED, RQ.ACCEPTED, RQ.ARCHIVED, PJ.SEQUENCED),  # ARCHIVED counts as sequenced
    ([], LB.REJECTED, RQ.REJECTED, RQ.REJECTED, PJ.PROCESSING),  # already ended
    # work left
    ([LB.POOLED], LB.REJECTED, RQ.PREPARED, RQ.PREPARED, PJ.PROCESSING),
    ([LB.PREPARING], LB.ARCHIVED, RQ.SAMPLES_RECEIVED, RQ.SAMPLES_RECEIVED, PJ.PROCESSING),
    ([LB.DRAFT], LB.REJECTED, RQ.PREPARED, RQ.PREPARED, PJ.PROCESSING),
    # the rest is sequenced or shared
    ([LB.SEQUENCED], LB.FAILED, RQ.PREPARED, RQ.DATA_PROCESSING, PJ.SEQUENCED),
    ([LB.SHARED], LB.FAILED, RQ.PREPARED, RQ.FINISHED, PJ.DELIVERED),
    ([LB.SHARED, LB.SHARED, LB.REJECTED], LB.ARCHIVED, RQ.DATA_PROCESSING, RQ.FINISHED, PJ.DELIVERED),
    ([LB.SHARED, LB.SEQUENCED], LB.FAILED, RQ.PREPARED, RQ.DATA_PROCESSING, PJ.SEQUENCED),
])
def test_statuses_after_cancelling(session: SyncSession, others, cancel_as, request_before, request_after, project_after):
    user, seq_request, project, libraries = _setup(session, LB.POOLED, *others, request=request_before)
    history = sa.select(sa.func.count()).select_from(models.StatusChange)
    before = session.scalar(history)

    planned = actions.plan_library_cancellation(session, libraries[:1], cancel_as)
    session.commit()
    assert session.scalar(history) == before and libraries[0].status == LB.POOLED  # planning changes nothing
    expected = {"seq_request": request_before, "project": PJ.PROCESSING} | {c.entity.name: c.dst for c in planned.changes}

    actions.cancel_libraries(session, libraries[:1], cancel_as, author=user)
    session.commit()
    assert [library.status for library in libraries] == [cancel_as, *others]
    assert (seq_request.status, project.status) == (request_after, project_after)
    assert expected == {"seq_request": request_after, "project": project_after}


def test_project_waits_for_its_other_requests(session: SyncSession):
    user, seq_request, project, libraries = _setup(session, LB.POOLED, LB.SHARED)
    session.info["transitions.mode"] = "record"
    other = create_library(session, user, create_seq_request(session, user))
    other.status = LB.POOLED
    actions.link_sample_library(session, create_sample(session, user, project).id, other.id)
    session.commit()

    actions.cancel_libraries(session, libraries[:1], LB.FAILED, author=user)
    session.commit()
    assert (seq_request.status, project.status) == (RQ.FINISHED, PJ.PROCESSING)


def test_history_and_comments(session: SyncSession):
    user, request_a, _, [a1, a2, _] = _setup(session, LB.POOLED, LB.POOLED, LB.SEQUENCED)
    _, request_b, _, [b1] = _setup(session, LB.POOLED)
    actions.cancel_libraries(session, [a1, a2, b1], LB.REJECTED, author=user, comment="  Contaminated ")
    session.commit()

    comments = session.scalars(sa.select(models.Comment)).all()
    assert sorted((c.seq_request_id, c.text, c.author_id) for c in comments) == [
        (request_a.id, "Contaminated", user.id), (request_b.id, "Contaminated", user.id),
    ]
    [run] = session.scalars(sa.select(models.OperationRun).where(models.OperationRun.operation == "library.cancel")).all()
    assert (run.comment, run.actor_id) == ("Contaminated", user.id)
    assert {(c.entity_type, c.entity_id) for c in run.changes} == {
        ("library", a1.id), ("library", a2.id), ("library", b1.id), ("seq_request", request_b.id),
    }
    [rule] = session.scalars(sa.select(models.OperationRun).where(models.OperationRun.operation == "worker.request_data_processing")).all()
    assert rule.kind == OperationKind.WORKER and rule.parent_run_id == run.id
    assert [(c.entity_type, c.entity_id) for c in rule.changes] == [("seq_request", request_a.id)]


def test_other_statuses_are_refused(session: SyncSession):
    user, _, _, libraries = _setup(session, LB.POOLED)
    with pytest.raises(exceptions.InvalidOperation):
        actions.cancel_libraries(session, libraries, LB.SHARED, author=user)
