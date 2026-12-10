"""Lane pools on a flow cell of the planning board (a plan, or a Draft experiment with separate lanes): a proposed
assignment of its pools to lanes, checked lane by lane for barcode clashes, saved only when submitted.

Barcodes are those of the libraries in each LIMS pool. A pool that has libraries without a barcode (not indexed
yet) is checked with the barcodes it has, and its lanes are flagged; a design pool has no libraries yet and is
not checked."""

import math
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
import sqlalchemy as sa

from opengsync_db import models, actions, categories as C

from . import barcode_utils, plan_board


@dataclass
class LanePool:
    """One pool of the flow cell (a card) and the lanes proposed for it."""
    card: plan_board.Card
    lanes: list[int]
    num_libraries: int = 0
    without_barcode: list[str] = field(default_factory=list)
    """Libraries of the pool that have no barcode yet."""

    @property
    def key(self) -> str:
        return self.card.key

    @property
    def name(self) -> str:
        return self.card.design.name

    @property
    def pool(self) -> models.Pool | None:
        return self.card.design.pool

    @property
    def num_m_reads(self) -> float | None:
        return self.card.num_m_reads

    @property
    def num_m_reads_per_lane(self) -> float | None:
        return self.num_m_reads / len(self.lanes) if self.num_m_reads and self.lanes else None


@dataclass
class LaneCheck:
    number: int
    pools: list[LanePool]
    m_reads: float
    capacity: float
    num_barcoded: int
    barcodes: pd.DataFrame
    """The lane's barcodes checked as Check Barcode Clashes does (barcode_utils.check_indices: distances as given
    and with i7, i5 or both reverse complemented), one row per barcode; "error" and "warning" per row."""
    unchecked: list[LanePool]
    """Pools on the lane with libraries that have no barcode (checked with the rest), or no libraries at all."""

    @property
    def over(self) -> bool:
        return self.capacity > 0 and self.m_reads > self.capacity + 1e-9

    @property
    def share(self) -> float | None:
        return self.m_reads / self.capacity if self.capacity > 0 else None

    @property
    def num_errors(self) -> int:
        """Libraries with a barcode identical to another one on the lane."""
        if self.barcodes.empty:
            return 0
        return self.barcodes.loc[self.barcodes["error"].notna(), "library_id"].nunique()

    @property
    def num_warnings(self) -> int:
        """Other libraries with a barcode close to another one (as given, or in another orientation)."""
        if self.barcodes.empty:
            return 0
        df = self.barcodes
        errors = set(df.loc[df["error"].notna(), "library_id"])
        return len(set(df.loc[df["warning"].notna(), "library_id"]) - errors)

    @property
    def status(self) -> str:
        """error, warning or ok (empty lanes are ok)."""
        if self.num_errors:
            return "error"
        if self.num_warnings or self.unchecked or self.over:
            return "warning"
        return "ok"


@dataclass
class Assignment:
    container: plan_board.Container
    pools: list[LanePool]
    lanes: list[LaneCheck]

    @property
    def num_lanes(self) -> int:
        return self.container.num_lanes

    @property
    def num_without_lanes(self) -> int:
        return sum(1 for p in self.pools if not p.lanes)

    @property
    def num_error_lanes(self) -> int:
        return sum(1 for lane in self.lanes if lane.num_errors)


def current_lanes(container: plan_board.Container) -> dict[str, list[int]]:
    """The lanes each pool has now: real lanes on the experiment, else planned ones."""
    return {
        card.key: sorted(lane for lane in (plan_board.pool_lanes(card.design, container.experiment) or []) if 1 <= lane <= container.num_lanes)
        for card in container.cards + container.experiment_cards
    }


def auto_lanes(container: plan_board.Container, lanes: dict[str, list[int]], mode: plan_board.SpreadMode) -> dict[str, list[int]]:
    """Lanes by plan_board.spread_on_lanes for every pool with known reads; the others keep the lanes given."""
    fct = container.flow_cell_type
    assert fct is not None
    cards = container.cards + container.experiment_cards
    reads = {c.key: c.num_m_reads for c in cards if c.num_m_reads}
    spread = plan_board.spread_on_lanes(reads, fct.num_lanes, fct.max_m_reads_per_lane, mode)
    return {c.key: spread.get(c.key, lanes.get(c.key, [])) for c in cards}


def _barcodes(session: Any, pool_ids: list[int]) -> pd.DataFrame:
    """One row per barcode of every library in the pools; a library without any barcode has one row with no
    sequence."""
    Lib, Idx = models.Library, models.LibraryIndex
    rows = session.execute(
        sa.select(
            Lib.id.label("library_id"), Lib.name.label("library_name"), Lib.pool_id.label("pool_id"),
            Idx.sequence_i7, Idx.sequence_i5, Idx.name_i7, Idx.name_i5,
            Idx.index_kit_i7_id.label("kit_i7_id"), Idx.index_kit_i5_id.label("kit_i5_id"), Idx.orientation,
        )
        .outerjoin(Idx, Idx.library_id == Lib.id)
        .where(Lib.pool_id.in_(pool_ids))
        .order_by(Lib.pool_id, Lib.id, Idx.id)
    ).all() if pool_ids else []
    columns = ["library_id", "library_name", "pool_id", "sequence_i7", "sequence_i5", "name_i7", "name_i5", "kit_i7_id", "kit_i5_id", "orientation"]
    df = pd.DataFrame([tuple(r) for r in rows], columns=columns)
    for column in ("sequence_i7", "sequence_i5"):
        df[column] = df[column].map(lambda s: s.strip() if isinstance(s, str) and s.strip() else None)
    return df


RC_COLUMNS = {
    "rc_min_hamming_bases": "RC[i7 + i5]",
    "rc_i7i5_min_hamming_bases": "RC[i7] + RC[i5]",
    "rc_i7_min_hamming_bases": "RC[i7] + i5",
    "rc_i5_min_hamming_bases": "i7 + RC[i5]",
}


def _check_lane(df: pd.DataFrame, pool_names: dict[int, str]) -> pd.DataFrame:
    """The lane's barcodes through barcode_utils.check_indices, as Check Barcode Clashes shows them. A barcode that
    would clash if an index were in another orientation (customers sometimes give them reversed) is a warning."""
    df = df.copy().reset_index(drop=True)
    df["pool"] = df["pool_id"].map(lambda i: pool_names.get(int(i), str(i)))
    df["index_type_id"] = C.IndexType.DUAL_INDEX.id
    df.loc[df["sequence_i5"].isna(), "index_type_id"] = C.IndexType.SINGLE_INDEX_I7.id
    if df.empty:
        for column in ("error", "warning", "combined_index", "min_hamming_bases"):
            df[column] = None
        return df
    df = barcode_utils.check_indices(df)
    if len(df) > 1:
        for column, label in RC_COLUMNS.items():
            if column not in df.columns:
                continue
            close = df["error"].isna() & df["warning"].isna() & pd.to_numeric(df[column], errors="coerce").lt(3)
            df.loc[close, "warning"] = df.loc[close, column].map(
                lambda d, label=label: f"Clashes if an index is in another orientation: {label} distance {int(d)} bp"
            )
    return df.sort_values(["pool_id", "library_id"]).reset_index(drop=True)


def check(session: Any, container: plan_board.Container, lanes: dict[str, list[int]]) -> Assignment:
    """The flow cell with the lanes given (by card key), each lane checked for barcode clashes."""
    fct = container.flow_cell_type
    n = container.num_lanes
    capacity = fct.max_m_reads_per_lane if fct is not None else 0.0
    pools = [
        LanePool(card=card, lanes=sorted({lane for lane in lanes.get(card.key, []) if 1 <= lane <= n}))
        for card in container.cards + container.experiment_cards
    ]
    pool_ids = [p.pool.id for p in pools if p.pool is not None]
    barcodes = _barcodes(session, pool_ids)
    pool_names = {p.pool.id: p.name for p in pools if p.pool is not None}
    has_barcode = barcodes["sequence_i7"].notna() | barcodes["sequence_i5"].notna()
    for p in pools:
        if p.pool is None:
            continue
        of_pool = barcodes[barcodes["pool_id"] == p.pool.id]
        p.num_libraries = of_pool["library_id"].nunique()
        barcoded = set(of_pool.loc[has_barcode[of_pool.index], "library_id"])
        p.without_barcode = sorted({r.library_name for r in of_pool.itertuples() if r.library_id not in barcoded})

    checks: list[LaneCheck] = []
    for number in range(1, n + 1):
        on_lane = [p for p in pools if number in p.lanes]
        ids = [p.pool.id for p in on_lane if p.pool is not None]
        df = barcodes[barcodes["pool_id"].isin(ids) & has_barcode]
        checks.append(LaneCheck(
            number=number, pools=on_lane,
            m_reads=sum(p.num_m_reads_per_lane or 0.0 for p in on_lane),
            capacity=capacity,
            num_barcoded=df["library_id"].nunique(),
            barcodes=_check_lane(df, pool_names),
            unchecked=[p for p in on_lane if p.pool is None or p.without_barcode or not p.num_libraries],
        ))
    return Assignment(container=container, pools=pools, lanes=checks)


@dataclass
class SaveResult:
    num_changed: int


def save(session: Any, container: plan_board.Container, lanes: dict[str, list[int]]) -> SaveResult:
    """Write the lanes: real lane links (through the platform's lane actions) for pools on the Draft experiment,
    planned lanes for the rest. Only pools whose lanes change are touched; a real pool's reads are split evenly
    over its lanes again, as the lane buttons do."""
    experiment = container.experiment
    n = container.num_lanes
    lane_rows: dict[int, models.Lane] = {}
    if experiment is not None:
        lane_rows = {lane.number: lane for lane in session.scalars(sa.select(models.Lane).where(models.Lane.experiment_id == experiment.id))}
    before = current_lanes(container)
    changed = 0
    for card in container.cards + container.experiment_cards:
        if card.key not in lanes:
            continue  # not in the submitted form (e.g. added to the flow cell meanwhile): left as it is
        wanted = sorted({lane for lane in lanes[card.key] if 1 <= lane <= n})
        if wanted == before.get(card.key, []):
            continue
        changed += 1
        design = card.design
        pool = design.pool
        if experiment is not None and pool is not None and pool.experiment_id == experiment.id:
            for link in list(pool.lane_links):
                if link.lane_num not in wanted:
                    actions.remove_pool_from_lane(session, experiment=experiment, pool=pool, lane=link.lane)
            session.refresh(pool)
            have = {link.lane_num for link in pool.lane_links}
            for number in wanted:
                if number not in have:
                    actions.add_pool_to_lane(session, experiment=experiment, pool=pool, lane=lane_rows[number])
            session.flush()
            session.refresh(pool)
            reads = pool.num_m_reads_requested
            for link in pool.lane_links:
                link.num_m_reads = reads / len(pool.lane_links) if reads and not math.isnan(reads) else None
        else:
            design.lanes = wanted or None
    session.flush()
    return SaveResult(num_changed=changed)
