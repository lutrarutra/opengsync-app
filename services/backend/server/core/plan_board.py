"""Planning board: pool designs as cards, placed in columns by how far along they are.

The board is a view. It never changes requests, pools or experiments; it reads their statuses and
says which record put a card in its column. Only cards with nothing linked are placed by hand
(PoolDesign.plan_stage). Linked cards follow, in this order of precedence:

1. the linked pool's experiment (on a flow cell, or done once the experiment is sequenced),
2. the linked pool's status,
3. the request (linked to the card, or else the pool's own request).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from sqlalchemy import orm

from opengsync_db import models, localize, utc_now, categories as C
from opengsync_db.transitions import status as transition_status

NEXT_STEP_LIMIT = 30
"""Linked requests get their next step from the status registry up to this many (one report each)."""
DONE_LIMIT = 60
"""Done cards are shown only on request, and at most this many (newest first)."""


@dataclass(frozen=True)
class ColumnDef:
    key: str
    label: str
    hint: str
    manual: bool = False


COLUMNS: list[ColumnDef] = [
    ColumnDef("heard", "Heard about", "Word of mouth, nothing agreed. Set by hand.", manual=True),
    ColumnDef("agreed", "Agreed", "Scope and timing settled, nothing in the platform yet. Set by hand.", manual=True),
    ColumnDef("requested", "Requested", "Request is Draft, Submitted or Accepted, or a linked pool is not stored yet."),
    ColumnDef("lab", "In the lab", "Request is Samples Stored: samples are being prepped and pooled."),
    ColumnDef("ready", "Ready to load", "Pool is Stored, or the request is Prepared."),
    ColumnDef("loaded", "On a flow cell", "Pool is in an experiment that has not finished sequencing."),
    ColumnDef("done", "Done or closed", "Pool sequenced, request processing or finished, or rejected / failed."),
]
COLUMN_BY_KEY = {c.key: c for c in COLUMNS}
MANUAL_STAGE_COLUMN = {C.PlanStage.HEARD_ABOUT: "heard", C.PlanStage.AGREED: "agreed"}
COLUMN_MANUAL_STAGE = {v: k for k, v in MANUAL_STAGE_COLUMN.items()}

_POOL_WAITING = (C.PoolStatus.DRAFT, C.PoolStatus.SUBMITTED, C.PoolStatus.ACCEPTED)
_POOL_DONE = (C.PoolStatus.SEQUENCED, C.PoolStatus.ARCHIVED, C.PoolStatus.REJECTED)
_EXPERIMENT_DONE = (
    C.ExperimentStatus.SEQUENCED, C.ExperimentStatus.DEMULTIPLEXED, C.ExperimentStatus.ARCHIVED,
    C.ExperimentStatus.FAILED, C.ExperimentStatus.CANCELED,
)
_REQUEST_COLUMN = {
    C.SeqRequestStatus.DRAFT: "requested",
    C.SeqRequestStatus.SUBMITTED: "requested",
    C.SeqRequestStatus.ACCEPTED: "requested",
    C.SeqRequestStatus.SAMPLES_RECEIVED: "lab",
    C.SeqRequestStatus.PREPARED: "ready",
    C.SeqRequestStatus.DATA_PROCESSING: "done",
    C.SeqRequestStatus.FINISHED: "done",
    C.SeqRequestStatus.ARCHIVED: "done",
    C.SeqRequestStatus.FAILED: "done",
    C.SeqRequestStatus.REJECTED: "done",
}


@dataclass
class Placement:
    column: str
    reason: str
    """Which record put the card here, in the platform's own words, e.g. "Pool P_0412 is Stored"."""
    warnings: list[str] = field(default_factory=list)


def request_of(design: models.PoolDesign) -> models.SeqRequest | None:
    """The card's own request, or else the linked pool's request."""
    if design.seq_request is not None:
        return design.seq_request
    if design.pool is not None:
        return design.pool.seq_request
    return None


def place(design: models.PoolDesign) -> Placement:
    pool = design.pool
    request = request_of(design)
    warnings: list[str] = []

    if design.seq_request is not None and pool is not None and pool.seq_request_id is not None \
            and pool.seq_request_id != design.seq_request_id:
        warnings.append(f"Pool {pool.name} belongs to request {pool.seq_request_id}, not to the linked request {design.seq_request_id}")

    if pool is not None:
        if pool.experiment is not None:
            exp = pool.experiment
            column = "done" if exp.status in _EXPERIMENT_DONE else "loaded"
            return Placement(column, f"Pool {pool.name} is on experiment {exp.name} ({exp.status.label})", warnings)
        if pool.status == C.PoolStatus.STORED:
            return Placement("ready", f"Pool {pool.name} is {pool.status.label}", warnings)
        if pool.status in _POOL_DONE:
            return Placement("done", f"Pool {pool.name} is {pool.status.label}", warnings)
        if pool.status == C.PoolStatus.REPOOLED:
            merged = pool.merged_to_pool
            warnings.append(f"Pool {pool.name} was re-pooled{f' into {merged.name}' if merged else ''}: link the new pool")
        if request is None:
            return Placement("requested", f"Pool {pool.name} is {pool.status.label}", warnings)

    if request is not None:
        column = _REQUEST_COLUMN.get(request.status, "requested")
        if request.status == C.SeqRequestStatus.PREPARED and pool is None:
            warnings.append("Request is Prepared: link its pool to follow it onto a flow cell")
        return Placement(column, f"Request {request.identifier} is {request.status.label}", warnings)

    return Placement(MANUAL_STAGE_COLUMN[design.plan_stage], "Nothing linked: set by hand", warnings)


def is_manual(design: models.PoolDesign) -> bool:
    return design.pool_id is None and design.seq_request_id is None


@dataclass
class Card:
    design: models.PoolDesign
    placement: Placement
    request: models.SeqRequest | None
    next_in_platform: str | None = None
    """Next step of the request's route, from the status registry (same text as its Status tab)."""
    blocker: str | None = None
    """Why that step is not done yet, from the status registry."""

    @property
    def manual(self) -> bool:
        return is_manual(self.design)

    @property
    def arrives_as(self) -> C.SubmissionType | None:
        return self.request.submission_type if self.request is not None else self.design.submission_type

    @property
    def num_m_reads(self) -> float | None:
        pool = self.design.pool
        if pool is not None and pool.num_m_reads_requested:
            return pool.num_m_reads_requested
        return self.design.num_m_requested_reads

    @property
    def reads_from_pool(self) -> bool:
        pool = self.design.pool
        return pool is not None and bool(pool.num_m_reads_requested)

    @property
    def cycles(self) -> str:
        d = self.design
        return f"{d.cycles_r1}-{d.cycles_i1}-{d.cycles_i2}-{d.cycles_r2}"

    @property
    def days_to_expected(self) -> int | None:
        if self.design.expected_date is None:
            return None
        return (self.design.expected_date - localize(utc_now()).date()).days


@dataclass
class Column:
    definition: ColumnDef
    cards: list[Card]

    @property
    def num_m_reads(self) -> float:
        return sum(c.num_m_reads or 0.0 for c in self.cards)


@dataclass
class Board:
    columns: list[Column]
    num_done: int
    show_done: bool

    @property
    def num_cards(self) -> int:
        return sum(len(c.cards) for c in self.columns)


def _sort_key(card: Card) -> tuple:
    d = card.design
    return (d.expected_date is None, d.expected_date or dt.date.max, d.id)


_OPTIONS = (
    orm.selectinload(models.PoolDesign.seq_request),
    orm.selectinload(models.PoolDesign.flow_cell_design),
    orm.selectinload(models.PoolDesign.pool).selectinload(models.Pool.experiment),
    orm.selectinload(models.PoolDesign.pool).selectinload(models.Pool.seq_request),
    orm.selectinload(models.PoolDesign.pool).selectinload(models.Pool.merged_to_pool),
)


def load(session: Any, show_done: bool = False) -> Board:
    """All pool designs that are not on an archived flow cell design, as a board."""
    FCD = models.FlowCellDesign
    stmt = (
        sa.select(models.PoolDesign)
        .outerjoin(FCD, FCD.id == models.PoolDesign.flow_cell_design_id)
        .where(sa.or_(FCD.id.is_(None), FCD.task_status < C.TaskStatus.COMPLETED))
        .options(*_OPTIONS)
    )
    designs = session.scalars(stmt).all()

    cards = [Card(d, place(d), request_of(d)) for d in designs]
    by_column: dict[str, list[Card]] = {c.key: [] for c in COLUMNS}
    for card in cards:
        by_column[card.placement.column].append(card)

    num_done = len(by_column["done"])
    if show_done:
        by_column["done"] = sorted(by_column["done"], key=lambda c: c.design.id, reverse=True)[:DONE_LIMIT]
    else:
        by_column["done"] = []

    for key in by_column:
        if key != "done":
            by_column[key].sort(key=_sort_key)

    # next step of each request's route, for cards not yet done; the same request is reported once
    reports: dict[int, tuple[str | None, str | None]] = {}
    for card in (c for key, cs in by_column.items() if key != "done" for c in cs):
        if card.request is None:
            continue
        if card.request.id not in reports and len(reports) >= NEXT_STEP_LIMIT:
            continue
        _add_next_step(session, card, reports)

    columns = [Column(c, by_column[c.key]) for c in COLUMNS if c.key != "done" or show_done]
    return Board(columns=columns, num_done=num_done, show_done=show_done)


def _add_next_step(session: Any, card: Card, reports: dict[int, tuple[str | None, str | None]]) -> None:
    request = card.request
    if request is None:
        return
    if request.id not in reports:
        report = transition_status.build(session, request)
        blocker = report.next_blockers[0].text if report.next_blockers else None
        reports[request.id] = (report.next_title, blocker)
    card.next_in_platform, card.blocker = reports[request.id]


def load_card(session: Any, pool_design_id: int) -> Card:
    """One card, e.g. to re-render it after a small edit."""
    design = session.scalars(
        sa.select(models.PoolDesign).where(models.PoolDesign.id == pool_design_id).options(*_OPTIONS)
    ).one()
    card = Card(design, place(design), request_of(design))
    if card.placement.column != "done":
        _add_next_step(session, card, {})
    return card


def parse_cycles(text: str) -> tuple[int, int, int, int]:
    """'51-8-8-51' (or '54+10+10+51', as the lab writes it) as R1, I1, I2, R2 cycles."""
    import re
    parts = [p for p in re.split(r"[\s\-+/,]+", text.strip()) if p]
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        raise ValueError("Cycles must be four numbers, R1-I1-I2-R2, e.g. 51-8-8-51")
    r1, i1, i2, r2 = (int(p) for p in parts)
    if max(r1, i1, i2, r2) > 1000:
        raise ValueError("Cycles must be at most 1000")
    return r1, i1, i2, r2
