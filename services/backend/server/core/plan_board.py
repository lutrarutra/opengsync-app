"""Planning board: plan which pools go on which flow cell.

Left, the pools to place: pool designs on no flow cell (possible pools, or real pools put on the board)
and LIMS pools that are on no experiment yet (Draft to Stored). Every LIMS pool shows as a card; a pool
whose card holds nothing yet has no pool design row, one is written with the first change (pool_card_design). Right, the containers: flow cell designs
("plans"), and Draft experiments. A plan can become an experiment; it then stays attached to it
(FlowCellDesign.experiment_id) and shows the experiment's real pools next to what is still to come.

The board writes pool designs and flow cell designs. It changes real records only through the platform's
own actions and rules: an experiment is created with the Create Experiment form, and is then changed on its
own page (locked on the board).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy import orm

from opengsync_db import models, localize, utc_now, categories as C, actions, queries as Q
from opengsync_db.core import read_structures
from opengsync_db.transitions import status as transition_status

NEXT_STEP_LIMIT = 30
"""Linked requests get their next step from the status registry up to this many (one report each)."""
REAL_POOL_LIMIT = 100
"""LIMS pools without a card listed at most: the newest ones, shown oldest first like the rest of the column."""

PLACEABLE_POOL_STATUSES = (C.PoolStatus.DRAFT, C.PoolStatus.SUBMITTED, C.PoolStatus.ACCEPTED, C.PoolStatus.STORED)
"""Real pools that can still be planned onto a flow cell."""
OPEN_EXPERIMENT_STATUS = C.ExperimentStatus.DRAFT
"""Only Draft experiments take pools, as on the experiment page."""


def reads(value: float | None) -> float | None:
    """A read count, or None when it is missing or not a number (some pools store NaN)."""
    if value is None or math.isnan(value):
        return None
    return value


def request_of(design: models.PoolDesign) -> models.SeqRequest | None:
    """The linked pool's request."""
    if design.pool is not None:
        return design.pool.seq_request
    return None


def cycles_text(r1: int | None, i1: int | None, i2: int | None, r2: int | None) -> str | None:
    if None in (r1, i1, i2, r2):
        return None
    return f"{r1}-{i1}-{i2}-{r2}"


Cycles = tuple[int, int, int, int]
"""R1, I1, I2, R2."""


def design_cycles(design: models.PoolDesign) -> Cycles | None:
    """The cycles set on the card, if all four are."""
    values = (design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2)
    return None if None in values else values  # type: ignore[return-value]


@dataclass
class PoolCycles:
    """The most cycles per read any library of a LIMS pool needs, from the libraries' read structures
    (Library.read_structure: its own or its protocol's)."""
    cycles: Cycles | None
    """None if no library has a read structure that maps to R1, I1, I2, R2."""
    num_libraries: int
    num_missing: int
    """Libraries without a (mappable) read structure: then `cycles` may be too low."""

    @property
    def complete(self) -> bool:
        return self.cycles is not None and self.num_missing == 0


def pool_cycles(session: Any, pool_ids: Any) -> dict[int, PoolCycles]:
    """PoolCycles of each pool (pools without libraries left out), in one query."""
    pool_ids = sorted({pid for pid in pool_ids if pid is not None})
    if not pool_ids:
        return {}
    L = models.Library
    rows = session.execute(sa.select(L.pool_id, L.read_structure).where(L.pool_id.in_(pool_ids))).all()
    per_pool: dict[int, list[dict[str, int] | None]] = {}
    for pool_id, read_structure in rows:
        per_pool.setdefault(pool_id, []).append(read_structures.cycles_per_read(read_structure) if read_structure else None)
    result: dict[int, PoolCycles] = {}
    for pool_id, libraries in per_pool.items():
        known = [c for c in libraries if c is not None]
        cycles = tuple(max(c.get(read, 0) for c in known) for read in read_structures.SEQUENCING_READS) if known else None
        result[pool_id] = PoolCycles(cycles, len(libraries), len(libraries) - len(known))  # type: ignore[arg-type]
    return result


def is_manual(design: models.PoolDesign) -> bool:
    return design.pool_id is None


def locked_reason(design: models.PoolDesign) -> str | None:
    """Why a card is locked (not dragged, only notes and to-dos change): it is on an experiment, which is changed
    on the experiment page."""
    pool = design.pool
    if pool is not None and pool.experiment_id is not None:
        name = pool.experiment.name if pool.experiment is not None else pool.experiment_id
        return f"Pool {pool.name} is on experiment {name}: change it on the experiment page"
    plan = design.flow_cell_design
    if plan is not None and plan.experiment is not None:
        return f"{plan.experiment.name} is an experiment: change it on the experiment page"
    return None


def pool_card_design(pool: models.Pool) -> models.PoolDesign:
    """The card of a LIMS pool that has no pool design yet: a pool design that is not saved. Saving it (with the
    first change made on the card) writes the row; until then nothing is written for the pool."""
    design = models.PoolDesign(
        name=pool.name[:models.PoolDesign.name.type.length], pool_id=pool.id,
        num_m_requested_reads=reads(pool.num_m_reads_requested),
    )
    # set without the relationship's events, so the unsaved card is not added to the session through the pool
    orm.attributes.set_committed_value(design, "pool", pool)
    return design


@dataclass
class Link:
    """Linking a card to a LIMS pool: whether it can be done, and what changes. When the pool has a card of its
    own (other), the two are merged into the linked card: its own values win, the pool card's fill in what it
    has not set, the pool card's notes and to-dos join it, and the pool card is deleted."""
    design: models.PoolDesign
    pool: models.Pool
    other: models.PoolDesign | None = None
    refusal: str | None = None
    warnings: list[str] = field(default_factory=list)
    """Where the card and the pool (or the pool's card) disagree: the card's value is kept."""
    taken: list[str] = field(default_factory=list)
    """What the card takes from the pool's card, which it had not set."""

    @property
    def num_entries(self) -> int:
        return len(self.other.entries) if self.other is not None else 0


def _merged_values(design: models.PoolDesign) -> list[tuple[str, Any, str | None]]:
    """A card's values that are merged one by one: (label, value, as shown)."""
    cycles = cycles_text(design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2)
    m_reads = reads(design.num_m_requested_reads)
    return [
        ("Reads", m_reads, f"{m_reads:g} M" if m_reads is not None else None),
        ("Cycles", cycles, cycles),
        ("Library type", design.library_type, design.library_type.abbreviation if design.library_type is not None else None),
        ("Samples", design.num_samples, str(design.num_samples) if design.num_samples is not None else None),
        ("Expected", design.expected_date, design.expected_date.isoformat() if design.expected_date is not None else None),
        ("On hold", design.hold_reason, design.hold_reason),
    ]


def plan_link(session: orm.Session, design: models.PoolDesign, pool: models.Pool, relink: bool = False) -> Link:
    """What linking the card to the pool would do. relink: the card may already stand for another pool (the
    link editor), not only a design pool. Writes nothing."""
    link = Link(design=design, pool=pool)
    if (reason := locked_reason(design)) is not None:
        link.refusal = reason
        return link
    if design.pool_id == pool.id:
        link.refusal = f"Card {design.name} already stands for pool {pool.name}"
        return link
    if design.pool_id is not None and not relink:
        link.refusal = f"Card {design.name} already stands for a LIMS pool"
        return link
    if pool.experiment_id is not None or pool.status not in PLACEABLE_POOL_STATUSES:
        link.refusal = f"Pool {pool.name} cannot be planned any more ({pool.status.label})"
        return link
    link.other = session.scalars(sa.select(models.PoolDesign).where(
        models.PoolDesign.pool_id == pool.id, models.PoolDesign.id.is_distinct_from(design.id),
    )).first()
    if link.other is not None and (reason := locked_reason(link.other)) is not None:
        link.refusal = reason
        return link

    if design.name != pool.name:
        link.warnings.append(f"Names differ: the card is called {design.name}, it takes the pool's name {pool.name}")
    card_reads, pool_reads = reads(design.num_m_requested_reads), reads(pool.num_m_reads_requested)
    if card_reads is not None and pool_reads is not None and abs(card_reads - pool_reads) > 1e-6:
        link.warnings.append(f"Reads differ: {card_reads:g} M planned on the card, {pool_reads:g} M requested for the pool; the pool's count is shown from now on")
    if design.library_type is not None and pool.libraries and design.library_type not in {lib.type for lib in pool.libraries}:
        link.warnings.append(f"Library type differs: the card expects {design.library_type.abbreviation}, the pool has none of that type")

    other = link.other
    if other is None:
        return link
    for (label, mine, mine_text), (_, theirs, theirs_text) in zip(_merged_values(design), _merged_values(other)):
        if theirs is None or (label == "Reads" and pool_reads is not None):
            continue  # the pool's own reads are shown once linked, warned about above
        if mine is None:
            link.taken.append(f"{label}: {theirs_text}")
        elif mine != theirs:
            link.warnings.append(f"{label}: {mine_text} on the card, {theirs_text} on the pool's card; the card's is kept")
    mine_plan, their_plan = design.flow_cell_design, other.flow_cell_design
    if their_plan is not None:
        if mine_plan is None:
            link.taken.append(f"Flow cell: {their_plan.name}" + (f", lanes {', '.join(map(str, other.lanes))}" if other.lanes else ""))
        elif mine_plan.id != their_plan.id:
            link.warnings.append(f"Flow cell: the card is on {mine_plan.name}, the pool's card on {their_plan.name}; it stays on {mine_plan.name}")
        elif other.lanes and design.lanes and sorted(other.lanes) != sorted(design.lanes):
            link.warnings.append(f"Lanes differ on {mine_plan.name}: {', '.join(map(str, design.lanes))} on the card, {', '.join(map(str, other.lanes))} on the pool's card; the card's are kept")
        elif other.lanes and not design.lanes:
            link.taken.append(f"Lanes: {', '.join(map(str, other.lanes))}")
    return link


def apply_link(session: orm.Session, link: Link) -> str:
    """Link the card to the pool as planned (plan_link, not refused); answers what was done."""
    design, pool, other = link.design, link.pool, link.other
    if link.refusal is not None:
        raise ValueError(link.refusal)
    num_entries, old_name = link.num_entries, design.name
    if other is not None:
        for attr in ("num_m_requested_reads", "library_type", "num_samples", "expected_date", "hold_reason"):
            if getattr(design, attr) is None:
                setattr(design, attr, getattr(other, attr))
        if cycles_text(design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2) is None and \
                cycles_text(other.cycles_r1, other.cycles_i1, other.cycles_i2, other.cycles_r2) is not None:
            design.cycles_r1, design.cycles_i1, design.cycles_i2, design.cycles_r2 = other.cycles_r1, other.cycles_i1, other.cycles_i2, other.cycles_r2
        if design.flow_cell_design_id is None and other.flow_cell_design_id is not None:
            design.flow_cell_design_id, design.lanes, design.position = other.flow_cell_design_id, other.lanes, other.position
        elif design.flow_cell_design_id == other.flow_cell_design_id and not design.lanes:
            design.lanes = other.lanes
        session.add(design)
        session.flush()  # the card has an id for the notes and to-dos it takes over
        session.execute(sa.update(models.TODOComment).where(models.TODOComment.pool_design_id == other.id).values(pool_design_id=design.id))
        session.expire(other, ["entries"])
        session.delete(other)
        session.flush()  # the pool is free for the card (one card per pool)
    design.pool_id = pool.id
    design.name = pool.name[:models.PoolDesign.name.type.length]  # the card now stands for the LIMS pool, and takes its name
    session.add(design)
    session.flush()
    session.expire(design, ["entries", "pool"])
    message = f"{old_name} is now pool {pool.name}"
    if other is not None:
        message += ", merged with the pool's card" + (f" ({num_entries} notes and to-dos moved over)" if num_entries else "")
    return message


def design_key(design: models.PoolDesign) -> str:
    """The card's key in the page: its pool design, or its pool while the card is not saved."""
    return str(design.id) if design.id is not None else f"pool-{design.pool_id}"


def design_ref(design: models.PoolDesign) -> dict[str, int | None]:
    """Query parameters naming the card for the board's routes."""
    return {"pool_design_id": design.id} if design.id is not None else {"pool_id": design.pool_id}


def pool_lanes(design: models.PoolDesign, experiment: models.Experiment | None) -> list[int] | None:
    """Lanes of the card: the pool's real lanes once it is on the experiment, else the planned ones."""
    pool = design.pool
    if experiment is not None and pool is not None and pool.experiment_id == experiment.id:
        return sorted({link.lane_num for link in pool.lane_links}) or None
    return design.lanes


def max_cycles(cycles: list[Cycles | None]) -> Cycles | None:
    """The most cycles per read (None values left out)."""
    known = [c for c in cycles if c is not None]
    return tuple(max(c[i] for c in known) for i in range(4)) if known else None  # type: ignore[return-value]


def cycle_target(experiment: models.Experiment | None, cycles: list[Cycles | None]) -> list[int] | None:
    """The cycles a flow cell runs, R1, I1, I2, R2: its experiment's once all are set, else the most any of its
    cards needs (`cycles`: each card's, Card.cycle_values; cards without cycles left out)."""
    e = experiment
    if e is not None and None not in (e.r1_cycles, e.i1_cycles, e.i2_cycles, e.r2_cycles):
        return [e.r1_cycles or 0, e.i1_cycles or 0, e.i2_cycles or 0, e.r2_cycles or 0]
    most = max_cycles(cycles)
    return list(most) if most is not None else None


def plan_cards(session: Any, plan: models.FlowCellDesign) -> list[Card]:
    """The cards on a plan, with their pools' cycles (to work out what the plan needs)."""
    designs = list(plan.pool_designs)
    lookup = pool_cycles(session, [d.pool_id for d in designs])
    return [make_card(d, lookup) for d in designs]


def plan_cycles(session: Any, plan: models.FlowCellDesign) -> Cycles | None:
    """The most cycles per read any card on the plan needs (as the board shows it)."""
    return max_cycles([card.cycle_values for card in plan_cards(session, plan)])


def card_cycle_target(session: Any, design: models.PoolDesign) -> list[int] | None:
    """The cycle target of the flow cell the card is on (None when on none), to render the card alone."""
    plan = design.flow_cell_design
    if plan is None:
        return None
    return cycle_target(plan.experiment, [card.cycle_values for card in plan_cards(session, plan)])


@dataclass
class Card:
    """A pool design: a possible pool, or a LIMS pool (its pool design possibly not saved yet)."""
    design: models.PoolDesign
    request: models.SeqRequest | None
    warnings: list[str] = field(default_factory=list)
    next_in_platform: str | None = None
    """Next step of the request's route, from the status registry (same text as its Status tab)."""
    blocker: str | None = None
    """Why that step is not done yet, from the status registry."""
    pool_cycles: PoolCycles | None = None
    """The LIMS pool's cycles from its libraries' read structures."""

    @property
    def saved(self) -> bool:
        return self.design.id is not None

    @property
    def key(self) -> str:
        return design_key(self.design)

    @property
    def ref(self) -> dict[str, int | None]:
        return design_ref(self.design)

    @property
    def manual(self) -> bool:
        return is_manual(self.design)

    @property
    def num_open_todos(self) -> int:
        return sum(1 for t in self.design.entries if t.task_status is not None and t.task_status != C.TaskStatus.COMPLETED)

    @property
    def num_notes(self) -> int:
        return sum(1 for t in self.design.entries if t.task_status is None)

    @property
    def locked(self) -> str | None:
        return locked_reason(self.design)

    @property
    def num_m_reads(self) -> float | None:
        pool = self.design.pool
        if pool is not None and reads(pool.num_m_reads_requested):
            return reads(pool.num_m_reads_requested)
        return reads(self.design.num_m_requested_reads)

    @property
    def reads_from_pool(self) -> bool:
        pool = self.design.pool
        return pool is not None and bool(reads(pool.num_m_reads_requested))

    @property
    def cycles_from_pool(self) -> bool:
        """The cycles come from the pool's libraries' read structures: when every library has one (they win over
        the card's, as the pool's reads do), or when only some have one and the card has none."""
        pc = self.pool_cycles
        if pc is None or pc.cycles is None:
            return False
        return pc.complete or design_cycles(self.design) is None

    @property
    def cycle_values(self) -> Cycles | None:
        if self.cycles_from_pool:
            return self.pool_cycles.cycles  # type: ignore[union-attr]
        return design_cycles(self.design)

    @property
    def cycles(self) -> str | None:
        values = self.cycle_values
        return cycles_text(*values) if values is not None else None

    @property
    def cycles_title(self) -> str:
        """Where the cycles come from, R1-I1-I2-R2."""
        if not self.cycles_from_pool:
            return "Cycles planned on this card, R1-I1-I2-R2"
        return f"Most cycles any library of pool {self.design.pool.name} needs, from their read structures, R1-I1-I2-R2"  # type: ignore[union-attr]

    @property
    def cycles_incomplete(self) -> str | None:
        """Why the pool's cycles may be too low: some libraries have no read structure."""
        pc = self.pool_cycles
        if not self.cycles_from_pool or pc is None or not pc.num_missing:
            return None
        return f"{pc.num_missing} of {pc.num_libraries} libraries have no read structure: the pool may need more cycles"

    @property
    def days_to_expected(self) -> int | None:
        if self.design.expected_date is None:
            return None
        return (self.design.expected_date - localize(utc_now()).date()).days


@dataclass
class Container:
    """A flow cell: a plan (flow cell design), a Draft experiment, or a plan that became an experiment."""
    plan: models.FlowCellDesign | None
    experiment: models.Experiment | None
    cards: list[Card]
    experiment_cards: list[Card]
    """Pools really on the experiment that no card on this plan stands for (their cards are not saved yet)."""

    @property
    def name(self) -> str:
        if self.experiment is not None:
            return self.experiment.name
        assert self.plan is not None
        return self.plan.name

    @property
    def flow_cell_type(self) -> C.FlowCellType | None:
        if self.experiment is not None:
            return self.experiment.workflow.flow_cell_type
        assert self.plan is not None
        return self.plan.stored_flow_cell_type

    @property
    def workflow(self) -> C.ExperimentWorkFlow | None:
        """The experiment's workflow, or the one the plan stands for."""
        if self.experiment is not None:
            return self.experiment.workflow
        assert self.plan is not None
        return plan_workflow(self.plan)

    @property
    def shared_lanes(self) -> bool:
        """Every pool on every lane (Standard), or separate lanes with each pool on the lanes picked for it (XP).
        An experiment's workflow decides."""
        if self.experiment is not None:
            return self.experiment.workflow.combined_lanes
        assert self.plan is not None
        return self.plan.shared_lanes

    @property
    def num_lanes(self) -> int:
        fct = self.flow_cell_type
        return fct.num_lanes if fct is not None else 0

    @property
    def lane_fill(self) -> list[tuple[int, float, float | None]]:
        """Per lane: number, planned M reads and share of the lane's capacity. Shared lanes split every pool
        evenly; otherwise a card's reads are split over its lanes, and real pools on the experiment over
        their lanes there."""
        n = self.num_lanes
        if n == 0:
            return []
        lane_reads = [0.0] * n
        if self.shared_lanes:
            lane_reads = [self.num_m_reads / n] * n
        else:
            for card in self.cards + self.experiment_cards:
                lanes = [lane for lane in (pool_lanes(card.design, self.experiment) or []) if 1 <= lane <= n]
                for lane in lanes:
                    lane_reads[lane - 1] += (card.num_m_reads or 0.0) / len(lanes)
        per_lane = self.flow_cell_type.max_m_reads_per_lane if self.flow_cell_type else 0
        return [(i + 1, r, r / per_lane if per_lane else None) for i, r in enumerate(lane_reads)]

    @property
    def num_without_lanes(self) -> int:
        if self.shared_lanes:
            return 0
        return sum(1 for c in self.cards + self.experiment_cards if not pool_lanes(c.design, self.experiment))

    @property
    def num_m_reads(self) -> float:
        return sum(c.num_m_reads or 0.0 for c in self.cards + self.experiment_cards)

    @property
    def fill(self) -> float | None:
        """Planned reads as a share of the flow cell's capacity."""
        fct = self.flow_cell_type
        if fct is None or fct.max_m_reads <= 0:
            return None
        return self.num_m_reads / fct.max_m_reads

    @property
    def num_pools(self) -> int:
        return len(self.cards) + len(self.experiment_cards)

    @property
    def num_without_cycles(self) -> int:
        return sum(1 for c in self.cards if c.cycles is None)

    @property
    def cycles(self) -> str | None:
        """Most cycles any card needs per read, R1-I1-I2-R2."""
        most = max_cycles([c.cycle_values for c in self.cards])
        return cycles_text(*most) if most is not None else None

    @property
    def cycle_target(self) -> list[int] | None:
        """The cycles the flow cell runs, R1, I1, I2, R2: the experiment's once all are set, else the most any card
        needs. A card below it does not use the flow cell's full read length."""
        return cycle_target(self.experiment, [c.cycle_values for c in self.cards])

    @property
    def experiment_blocker(self) -> str | None:
        """Why the plan cannot become an experiment yet (it has design pools); None for experiments."""
        if self.plan is None or self.experiment is not None:
            return None
        return experiment_blocker(self.plan)

    @property
    def experiment_cycles(self) -> str | None:
        e = self.experiment
        return cycles_text(e.r1_cycles, e.i1_cycles, e.i2_cycles, e.r2_cycles) if e is not None else None


@dataclass
class Board:
    cards: list[Card]
    """Pool designs on no flow cell."""
    pool_cards: list[Card]
    """Cards (not saved yet) of LIMS pools on no experiment and with no pool design."""
    num_pools_total: int
    containers: list[Container]
    released: list[str] = field(default_factory=list)
    """Cards that came back from plans whose experiment left Draft, while loading this board."""

    @property
    def possible_cards(self) -> list[Card]:
        """Design pools: cards with no LIMS pool behind them."""
        return [c for c in self.cards if c.design.pool_id is None]

    @property
    def real_cards(self) -> list[Card]:
        """Cards of LIMS pools, taken off a flow cell."""
        return [c for c in self.cards if c.design.pool_id is not None]

    @property
    def lims_cards(self) -> list[Card]:
        """The LIMS pools column, by pool ID, oldest first."""
        return sorted(self.real_cards + self.pool_cards, key=lambda c: c.design.pool_id or 0)

    @property
    def num_m_reads_possible(self) -> float:
        return sum(c.num_m_reads or 0.0 for c in self.possible_cards)

    @property
    def num_m_reads_real(self) -> float:
        return sum(c.num_m_reads or 0.0 for c in self.lims_cards)


def _warnings(design: models.PoolDesign) -> list[str]:
    warnings: list[str] = []
    pool = design.pool
    if pool is not None and pool.status == C.PoolStatus.REPOOLED:
        merged = pool.merged_to_pool
        warnings.append(f"Pool {pool.name} was re-pooled{f' into {merged.name}' if merged else ''}: link the new pool")
    elif pool is not None and pool.status not in PLACEABLE_POOL_STATUSES and pool.experiment_id is None:
        warnings.append(f"Pool {pool.name} is {pool.status.label}")
    return warnings


def make_card(design: models.PoolDesign, cycles: dict[int, PoolCycles] | None = None) -> Card:
    """cycles: the pools' cycles (pool_cycles), looked up for all cards at once."""
    return Card(design, request_of(design), _warnings(design), pool_cycles=(cycles or {}).get(design.pool_id))  # type: ignore[arg-type]


def _sort_key(card: Card) -> tuple:
    """Order set by hand on the board; cards never placed come last, oldest first."""
    d = card.design
    return (d.position is None, d.position or 0, d.id)


_DESIGN_OPTIONS = (
    orm.selectinload(models.PoolDesign.entries),
    orm.selectinload(models.PoolDesign.flow_cell_design).selectinload(models.FlowCellDesign.experiment),
    orm.selectinload(models.PoolDesign.pool).selectinload(models.Pool.experiment),
    orm.selectinload(models.PoolDesign.pool).selectinload(models.Pool.seq_request),
    orm.selectinload(models.PoolDesign.pool).selectinload(models.Pool.merged_to_pool),
)


_EXPERIMENT_POOL_OPTIONS = (
    orm.selectinload(models.Pool.lane_links),
    orm.selectinload(models.Pool.seq_request),
)


def release_closed_plans(session: Any) -> list[str]:
    """A plan whose experiment has left Draft drops off the board. Cards on it that did not make it onto the
    experiment (a design pool, or a LIMS pool that was not added) go back to the pool columns, on hold with
    the reason, so nothing planned disappears silently."""
    PD, FCD, E, P = models.PoolDesign, models.FlowCellDesign, models.Experiment, models.Pool
    rows = session.execute(
        sa.select(PD, E)
        .join(FCD, FCD.id == PD.flow_cell_design_id)
        .join(E, E.id == FCD.experiment_id)
        .outerjoin(P, P.id == PD.pool_id)
        .where(E.status != OPEN_EXPERIMENT_STATUS)
        .where(sa.or_(P.id.is_(None), P.experiment_id.is_distinct_from(E.id)))
    ).all()
    released: list[str] = []
    for design, experiment in rows:
        released.append(f"{design.name} is back from {experiment.name} (now {experiment.status.label}), on hold")
        design.flow_cell_design_id = None
        design.lanes = None
        if design.hold_reason is None:
            design.hold_reason = f"Not added to {experiment.name} before it was {experiment.status.label}"[:256]
    # a pool that has since been put on another experiment (e.g. on the experiment page) is no longer planned on
    # this flow cell: the card leaves the plan and is shown with the experiment the pool is on
    moved = session.execute(
        sa.select(PD, FCD, P)
        .join(FCD, FCD.id == PD.flow_cell_design_id)
        .join(P, P.id == PD.pool_id)
        .where(FCD.task_status < C.TaskStatus.COMPLETED)
        .where(P.experiment_id.is_not(None))
        .where(P.experiment_id.is_distinct_from(FCD.experiment_id))
        .options(orm.selectinload(P.experiment))
    ).all()
    for design, plan, pool in moved:
        released.append(f"{design.name} is on experiment {pool.experiment.name}, taken off {plan.name}")
        design.flow_cell_design_id = None
        design.lanes = None
    # a LIMS pool joins a Draft experiment as soon as it is planned on its flow cell; one that is not on it (any
    # more) was taken off the experiment (e.g. on the experiment page): the card leaves the flow cell too and the
    # pool is back with the LIMS pools
    removed = session.execute(
        sa.select(PD, E, P)
        .join(FCD, FCD.id == PD.flow_cell_design_id)
        .join(E, E.id == FCD.experiment_id)
        .join(P, P.id == PD.pool_id)
        .where(E.status == OPEN_EXPERIMENT_STATUS)
        .where(P.experiment_id.is_(None))
    ).all()
    for design, experiment, pool in removed:
        released.append(f"{pool.name} is not on {experiment.name} (any more): back with the LIMS pools")
        design.flow_cell_design_id = None
        design.lanes = None
    if rows or moved or removed:
        session.flush()
    return released


def board_plans_select() -> sa.Select:
    """The flow cell plans on the board: not experiments yet, and plans of Draft experiments (completed and archived
    plans are from the old Design tab). Also used by the timeline."""
    FCD, E = models.FlowCellDesign, models.Experiment
    return (
        sa.select(FCD)
        .outerjoin(E, E.id == FCD.experiment_id)
        .where(FCD.task_status < C.TaskStatus.COMPLETED)
        .where(sa.or_(FCD.experiment_id.is_(None), E.status == OPEN_EXPERIMENT_STATUS))
    )


def board_designs_select(plan_ids: list[int]) -> sa.Select:
    """The cards on the board: on one of its plans (plan_ids), or on no flow cell while their pool (if any) can
    still be planned. Also used by the timeline."""
    PD, P = models.PoolDesign, models.Pool
    return (
        sa.select(PD)
        .outerjoin(P, P.id == PD.pool_id)
        .where(sa.or_(
            PD.flow_cell_design_id.in_(plan_ids) if plan_ids else sa.false(),
            # on no flow cell, and the pool (if any) can still be planned
            sa.and_(
                PD.flow_cell_design_id.is_(None),
                sa.or_(P.id.is_(None), sa.and_(P.experiment_id.is_(None), P.status.in_(PLACEABLE_POOL_STATUSES + (C.PoolStatus.REPOOLED,)))),
            ),
        ))
    )


def load(session: Any) -> Board:
    PD, FCD, E, P = models.PoolDesign, models.FlowCellDesign, models.Experiment, models.Pool
    released = release_closed_plans(session)

    plans = session.scalars(
        board_plans_select()
        .options(
            orm.selectinload(FCD.experiment).selectinload(E.pools).options(*_EXPERIMENT_POOL_OPTIONS),
            orm.selectinload(FCD.entries),
        )
        .order_by(FCD.id)
    ).all()
    planned_experiment_ids = {p.experiment_id for p in plans if p.experiment_id is not None}
    plan_ids = [p.id for p in plans]

    experiments = session.scalars(
        sa.select(E).where(E.status == OPEN_EXPERIMENT_STATUS)
        .options(orm.selectinload(E.pools).options(*_EXPERIMENT_POOL_OPTIONS))
        .order_by(E.id)
    ).all()
    lone_experiments = [e for e in experiments if e.id not in planned_experiment_ids]

    designs = session.scalars(board_designs_select(plan_ids).options(*_DESIGN_OPTIONS)).all()
    designed_pool_ids = set(session.scalars(sa.select(PD.pool_id).where(PD.pool_id.is_not(None))).all())

    pool_filter = sa.and_(P.experiment_id.is_(None), P.status.in_(PLACEABLE_POOL_STATUSES), P.id.not_in(designed_pool_ids) if designed_pool_ids else sa.true())
    num_pools_total = session.scalar(sa.select(sa.func.count()).select_from(P).where(pool_filter)) or 0
    pools = session.scalars(
        sa.select(P).where(pool_filter)
        .options(orm.selectinload(P.seq_request))
        .order_by(P.id.desc())
        .limit(REAL_POOL_LIMIT)
    ).all()[::-1]

    # every pool's cycles from its libraries' read structures, in one query
    cycles = pool_cycles(session, [d.pool_id for d in designs] + [p.id for p in pools] + [p.id for e in experiments for p in e.pools])

    by_plan: dict[int, list[Card]] = {pid: [] for pid in plan_ids}
    loose: list[Card] = []
    for design in designs:
        card = make_card(design, cycles)
        if design.flow_cell_design_id is None:
            loose.append(card)
        else:
            by_plan[design.flow_cell_design_id].append(card)

    # pools on experiments keep their saved card (notes, to-dos) where they have one
    experiment_pool_ids = [p.id for e in experiments for p in e.pools]
    saved_designs = {
        d.pool_id: d for d in session.scalars(
            sa.select(PD).where(PD.pool_id.in_(experiment_pool_ids)).options(*_DESIGN_OPTIONS)
        ).all()
    } if experiment_pool_ids else {}

    def experiment_cards(experiment: models.Experiment, covered: set[int | None]) -> list[Card]:
        pools = sorted((p for p in experiment.pools if p.id not in covered), key=lambda p: p.id)
        return [make_card(saved_designs.get(p.id) or pool_card_design(p), cycles) for p in pools]

    containers: list[Container] = []
    for experiment in lone_experiments:
        containers.append(Container(None, experiment, [], experiment_cards(experiment, set())))
    for plan in plans:
        cards = sorted(by_plan[plan.id], key=_sort_key)
        on_experiment = experiment_cards(plan.experiment, {c.design.pool_id for c in cards}) if plan.experiment is not None else []
        containers.append(Container(plan, plan.experiment, cards, on_experiment))
    # experiments first, then plans, oldest first
    containers.sort(key=lambda c: (c.experiment is None, c.experiment.id if c.experiment else 0, c.plan.id if c.plan else 0))

    loose.sort(key=_sort_key)
    pool_cards = [make_card(pool_card_design(p), cycles) for p in pools]
    # the next step of a request is looked up for a limited number of requests: cards with notes first
    _add_next_steps(session, loose + [c for ct in containers for c in ct.cards] + pool_cards)
    return Board(cards=loose, pool_cards=pool_cards, num_pools_total=num_pools_total, containers=containers, released=released)


def _add_next_steps(session: Any, cards: list[Card]) -> None:
    reports: dict[int, tuple[str | None, str | None]] = {}
    for card in cards:
        if card.request is None or card.locked:
            continue
        if card.request.id not in reports:
            if len(reports) >= NEXT_STEP_LIMIT:
                continue
            report = transition_status.build(session, card.request)
            blocker = report.next_blockers[0].text if report.next_blockers else None
            reports[card.request.id] = (report.next_title, blocker)
        card.next_in_platform, card.blocker = reports[card.request.id]


def load_card(session: Any, pool_design_id: int) -> Card:
    """One card, e.g. to re-render it after a small edit."""
    design = session.scalars(
        sa.select(models.PoolDesign).where(models.PoolDesign.id == pool_design_id).options(*_DESIGN_OPTIONS)
    ).one()
    card = make_card(design, pool_cycles(session, [design.pool_id]))
    _add_next_steps(session, [card])
    return card


def parse_cycles(text: str, required: bool = True) -> tuple[int, int, int, int] | None:
    """'51-8-8-51' (or '54+10+10+51', as the lab writes it) as R1, I1, I2, R2 cycles."""
    parts = [p for p in re.split(r"[\s\-+/,]+", text.strip()) if p]
    if not parts and not required:
        return None
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        raise ValueError("Cycles must be four numbers, R1-I1-I2-R2, e.g. 51-8-8-51")
    r1, i1, i2, r2 = (int(p) for p in parts)
    if max(r1, i1, i2, r2) > 1000:
        raise ValueError("Cycles must be at most 1000")
    return r1, i1, i2, r2


WORKFLOW_GROUPS: list[tuple[str, list[C.ExperimentWorkFlow]]] = [
    ("NovaSeq X", C.ExperimentWorkFlow.novaseq_x_workflows()),
    ("NovaSeq 6000", C.ExperimentWorkFlow.novaseq_6k_workflows()),
    ("MiSeq", C.ExperimentWorkFlow.miseq_workflows()),
]
"""Workflows offered for a plan, grouped by sequencer; any the groups miss are added under Other."""
_grouped = {w for _, ws in WORKFLOW_GROUPS for w in ws}
if (_other := [w for w in C.ExperimentWorkFlow.as_list() if w not in _grouped]):
    WORKFLOW_GROUPS.append(("Other", _other))


def plan_workflow(plan: models.FlowCellDesign) -> C.ExperimentWorkFlow | None:
    """The workflow a plan stands for: the one with its flow cell type and lane mode (each pair has at most one).
    None while no flow cell type is chosen, or for an old plan whose pair has no workflow."""
    fct = plan.stored_flow_cell_type
    if fct is None:
        return None
    return next((w for w in C.ExperimentWorkFlow.as_list() if w.flow_cell_type == fct and w.combined_lanes == plan.shared_lanes), None)


def default_workflow(flow_cell_type: C.FlowCellType | None, shared_lanes: bool) -> C.ExperimentWorkFlow | None:
    """The workflow for a flow cell type and lane mode (Standard shares lanes, XP does not), to prefill
    the Create Experiment form."""
    if flow_cell_type is None:
        return None
    matches = [w for w in C.ExperimentWorkFlow.as_list() if w.flow_cell_type == flow_cell_type]
    matches.sort(key=lambda w: w.combined_lanes != shared_lanes)
    return matches[0] if matches else None


def add_to_experiment(session: Any, design: models.PoolDesign, experiment: models.Experiment) -> list[int] | None:
    """Add the card's LIMS pool (any status) to a Draft experiment if it is on no experiment: linked as "Select pools" on
    the experiment does (shared lanes: on every lane). With separate lanes it is also put on the lanes planned for
    it, as "add to lane" on the experiment page does. Returns the lanes it is on, or None if it was not added."""
    pool = design.pool
    if pool is None or pool.experiment_id is not None:
        return None
    actions.link_pool_experiment(session, experiment=experiment, pool=pool)
    num_lanes = experiment.workflow.flow_cell_type.num_lanes
    if experiment.workflow.combined_lanes:
        return list(range(1, num_lanes + 1))
    lanes = sorted({lane for lane in (design.lanes or []) if 1 <= lane <= num_lanes})
    for number in lanes:
        lane = session.get_one(Q.lane.select(experiment_id=experiment.id, number=number))
        actions.add_pool_to_lane(session, experiment=experiment, pool=pool, lane=lane)
    return lanes


@dataclass
class PreviewRow:
    """What creating the experiment does with one card of the plan."""
    design: models.PoolDesign
    added: bool
    """Added to the experiment now (a LIMS pool on no experiment)."""
    note: str
    lanes: list[int]
    """Lanes it goes on, now (added) or once it is in the LIMS and added (a design pool)."""
    num_m_reads: float | None


@dataclass
class ExperimentPreview:
    plan: models.FlowCellDesign
    workflow: C.ExperimentWorkFlow | None
    rows: list[PreviewRow]
    lanes: list[tuple[int, list[PreviewRow], float]]
    """Per lane of the workflow: the pools on it (added now, or planned for later) and the reads added now."""
    warnings: list[str]

    @property
    def num_added(self) -> int:
        return sum(1 for r in self.rows if r.added)


def experiment_preview(plan: models.FlowCellDesign, workflow: C.ExperimentWorkFlow | None) -> ExperimentPreview:
    """What creating an experiment with this workflow from the plan does with each of its pools, and which lanes
    they go on; the same rules as add_to_experiment."""
    workflow = workflow or plan_workflow(plan)
    num_lanes = workflow.flow_cell_type.num_lanes if workflow else 0
    warnings: list[str] = []
    planned = plan_workflow(plan)
    if workflow is not None and planned is not None and workflow != planned:
        warnings.append(f"The plan is for {planned.label}; the experiment gets {workflow.label}")
    rows: list[PreviewRow] = []
    for design in sorted(plan.pool_designs, key=lambda d: (d.position is None, d.position or 0, d.id)):
        pool = design.pool
        num_m = reads(pool.num_m_reads_requested) if pool is not None and reads(pool.num_m_reads_requested) else reads(design.num_m_requested_reads)
        # the lanes it goes on, now or once it is added: shared lanes every lane, else the ones planned for it
        if workflow is None:
            lanes = []
        elif workflow.combined_lanes:
            lanes = list(range(1, num_lanes + 1))
        else:
            lanes = sorted({lane for lane in (design.lanes or []) if 1 <= lane <= num_lanes})
            dropped = sorted({lane for lane in (design.lanes or []) if lane > num_lanes})
            if dropped:
                warnings.append(f"{design.name}: lane{'s' if len(dropped) > 1 else ''} {', '.join(map(str, dropped))} not on a {workflow.flow_cell_type.label}")
        no_lane = workflow is not None and not workflow.combined_lanes and not lanes
        if pool is None:
            rows.append(PreviewRow(design, False, "Not in the LIMS yet: stays planned on the flow cell", lanes, num_m))
        elif pool.experiment_id is not None:
            rows.append(PreviewRow(design, False, f"Already on experiment {pool.experiment.name if pool.experiment else pool.experiment_id}", [], num_m))
        else:
            rows.append(PreviewRow(design, True, "Added, on no lane yet: pick its lanes on the experiment page" if no_lane else "Added", lanes, num_m))
    lane_rows: list[tuple[int, list[PreviewRow], float]] = []
    for number in range(1, num_lanes + 1):
        on = [r for r in rows if number in r.lanes]
        lane_rows.append((number, on, sum((r.num_m_reads or 0.0) / len(r.lanes) for r in on if r.added)))
    return ExperimentPreview(plan, workflow, rows, lane_rows, warnings)


_EPS = 1e-9


SpreadMode = Literal["fill", "even"]


def _lane_loads(reads: dict[Any, float], lanes: dict[Any, list[int]], num_lanes: int) -> list[float]:
    load = [0.0] * num_lanes
    for key, numbers in lanes.items():
        for n in numbers:
            load[n - 1] += max(reads[key], 0.0) / len(numbers)
    return load


def _num_splits(lanes: dict[Any, list[int]]) -> int:
    return sum(len(v) - 1 for v in lanes.values())


def spread_on_lanes(reads: dict[Any, float], num_lanes: int, capacity: float, mode: SpreadMode = "fill") -> dict[Any, list[int]]:
    """Lanes for each pool on a flow cell with separate lanes (1-based), as the platform splits reads: a pool on
    k lanes puts reads/k on each. Biggest pools first. Both modes split as few pools as possible: a pool that fits
    on one lane stays on one lane, a bigger one goes on as few lanes as hold it. Then:

    "fill": lanes are filled up in order (a pool goes on the fullest lane that still has room), so empty lanes
    stay free for pools still to come; fewest lanes used.
    "even": a pool goes on the emptiest lane, so the lanes carry about the same reads; most even.

    Two packings are tried (fullest-first and emptiest-first); the one splitting fewer pools wins, then the one
    with less over capacity, then the mode's preference. When the flow cell is over capacity, what is left over
    goes on the emptiest lanes."""
    if num_lanes <= 0 or not reads:
        return {}
    order = sorted(reads, key=lambda k: (-reads[k], str(k)))

    def min_lanes(r: float) -> int:
        return min(max(1, math.ceil(r / capacity - _EPS)) if capacity > 0 else 1, num_lanes)

    def pack(tight: bool) -> dict[Any, list[int]]:
        load = [0.0] * num_lanes
        lanes: dict[Any, list[int]] = {}
        for key in order:
            r = max(reads[key], 0.0)
            chosen: list[int] | None = None
            for k in range(min_lanes(r), num_lanes + 1):
                room = [i for i in range(num_lanes) if load[i] + r / k <= capacity + _EPS]
                if len(room) >= k:
                    # tight: the fullest lanes that still have room (then the lowest numbers); else the emptiest
                    chosen = sorted(room, key=lambda i: (-load[i], i) if tight else (load[i], i))[:k]
                    break
            if chosen is None:  # over capacity: as few lanes as hold it, the emptiest
                chosen = sorted(range(num_lanes), key=lambda i: (load[i], i))[:min_lanes(r)]
            for i in chosen:
                load[i] += r / len(chosen)
            lanes[key] = sorted(i + 1 for i in chosen)
        return lanes

    def score(lanes: dict[Any, list[int]]) -> tuple[int, float, float]:
        load = _lane_loads(reads, lanes, num_lanes)
        over = round(sum(max(0.0, x - capacity) for x in load), 6)
        prefer = sum(1 for x in load if x > 0) if mode == "fill" else round(max(load) - min(load), 6)
        return _num_splits(lanes), over, prefer

    # ties: the packing that suits the mode, tried first
    first, second = (pack(tight=True), pack(tight=False)) if mode == "fill" else (pack(tight=False), pack(tight=True))
    return min(first, second, key=score)


def experiment_blocker(plan: models.FlowCellDesign) -> str | None:
    """Why the plan cannot become an experiment yet: only real (LIMS) pools go on an experiment, so every design
    pool on it must be linked to a LIMS pool or taken off first."""
    designs = [d.name for d in plan.pool_designs if d.pool_id is None]
    if not designs:
        return None
    return (f"{len(designs)} design pool{'s' if len(designs) > 1 else ''} on it ({', '.join(designs)}): "
            "link them to LIMS pools or take them off first")


def open_plans(session: Any) -> list[models.FlowCellDesign]:
    """Plans that can still become an experiment (offered in the Create Experiment form)."""
    FCD = models.FlowCellDesign
    return list(session.scalars(
        sa.select(FCD).where(FCD.experiment_id.is_(None), FCD.task_status < C.TaskStatus.COMPLETED)
        .options(orm.selectinload(FCD.pool_designs)).order_by(FCD.id)
    ).all())
