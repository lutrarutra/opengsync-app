"""What the statuses of requests and projects become once libraries are cancelled.

`plan()` only reads. The review step of the Cancel Libraries workflow shows its result and
`actions.cancel_libraries` applies it, so both always agree. The rules are the guards of the status
worker's operations, in the worker's order, plus two rules of the workflow itself: a request whose
libraries are all cancelled is archived, and a project whose remaining libraries are shared is delivered.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Iterable, Mapping

import sqlalchemy as sa

from ..categories import ExtendedEnum, LibraryStatus, ProjectStatus, SeqRequestStatus
from .core import Entity, Operation, below
from .operations import lab, worker
from .relations import PROJECT_LIBRARIES, REQUEST_LIBRARIES, Relation
from .rules import ChildrenAll, ChildrenAny, Snapshot, StatusIn
from . import entities as E

ALL_CANCELLED = StatusIn(
    frozenset(SeqRequestStatus) - {SeqRequestStatus.FAILED, SeqRequestStatus.REJECTED, SeqRequestStatus.ARCHIVED}
) & ChildrenAll(REQUEST_LIBRARIES, LibraryStatus.cancelled(), nonempty=True)

REST_SHARED = (
    StatusIn(below(ProjectStatus.DELIVERED))
    & ChildrenAll(PROJECT_LIBRARIES, LibraryStatus.finished())
    & ChildrenAny(PROJECT_LIBRARIES, frozenset([LibraryStatus.SHARED]))
)
"""Like the guard of 'Complete project', with data that was really shared. A DRAFT library holds the project back."""


class ProjectedSnapshot(Snapshot):
    """Counts children as if the given libraries already had their new status."""

    def __init__(self, session: Any, library_status: Mapping[int, LibraryStatus]) -> None:
        super().__init__(session)
        self.library_status = dict(library_status)

    def counts(self, relation: Relation, obj: Any) -> dict[Any, int]:
        key = self._key(relation, obj)
        if key in self._counts or relation.child != E.LIBRARY or not self.library_status:
            return super().counts(relation, obj)
        counts = dict(super().counts(relation, obj))
        model = relation.child.model
        rows = self.session.execute(
            sa.select(model.id, model.status).where(relation.where(obj), model.id.in_(self.library_status))
        ).all()
        self.queries += 1
        for library_id, status in rows:
            new_status = self.library_status[library_id]
            counts[status] -= 1
            counts[new_status] = counts.get(new_status, 0) + 1
        self._counts[key] = {status: n for status, n in counts.items() if n > 0}
        return self._counts[key]


@dataclass(frozen=True)
class PlannedChange:
    operation: Operation
    entity: Entity
    obj: Any
    src: ExtendedEnum
    dst: ExtendedEnum
    reason: str


def _worker_rules(entity: Entity) -> list[tuple[Operation, ExtendedEnum]]:
    """The worker's rules for the entity, in its order, with the status each one sets."""
    rules = []
    for op in worker.ORDER:
        if op.subject == entity:
            [eff] = op.effects
            [dst] = eff.dst  # type: ignore[misc]
            rules.append((op, dst))
    return rules


def _follow_worker(snapshot: Snapshot, entity: Entity, obj: Any) -> list[PlannedChange]:
    changes = []
    # rules read only the id and status of the record; a stand-in carries the status from rule to rule
    record: Any = SimpleNamespace(id=obj.id, status=obj.status)
    for op, dst in _worker_rules(entity):
        assert op.guard is not None
        if op.guard.evaluate(snapshot, record).holds:
            changes.append(PlannedChange(op, entity, obj, record.status, dst, op.reason or op.label))
            record.status = dst
    return changes


def plan(
    session: Any, seq_requests: Iterable[Any], projects: Iterable[Any], library_status: Mapping[int, LibraryStatus],
) -> list[PlannedChange]:
    """The status changes of these requests and projects once the libraries (id -> new status) are changed."""
    snapshot = ProjectedSnapshot(session, library_status)
    changes: list[PlannedChange] = []
    for seq_request in seq_requests:
        if ALL_CANCELLED.evaluate(snapshot, seq_request).holds:
            changes.append(PlannedChange(
                lab.CANCEL_LIBRARIES, E.SEQ_REQUEST, seq_request, seq_request.status, SeqRequestStatus.ARCHIVED,
                "all libraries of the request are failed, rejected or archived",
            ))
        else:
            changes.extend(_follow_worker(snapshot, E.SEQ_REQUEST, seq_request))
    for project in projects:
        if REST_SHARED.evaluate(snapshot, project).holds:
            changes.append(PlannedChange(
                lab.CANCEL_LIBRARIES, E.PROJECT, project, project.status, ProjectStatus.DELIVERED,
                "all libraries of the project that were not cancelled are shared",
            ))
            continue
        changes.extend(_follow_worker(snapshot, E.PROJECT, project))
    return changes
