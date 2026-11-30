from datetime import date, datetime, timezone
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .Base import Base
from .Pool import Pool
from ..categories import LibraryType, PlanStage, SubmissionType
from ..core.EnumColumn import EnumColumn


if TYPE_CHECKING:
    from .FlowCellDesign import FlowCellDesign
    from .SeqRequest import SeqRequest
    from .TODOComment import TODOComment

class PoolDesign(Base):
    __tablename__ = "pool_design"
    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(sa.String(Pool.name.type.length), nullable=False, index=True)

    cycles_r1: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False)
    cycles_i1: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False)
    cycles_i2: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False)
    cycles_r2: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False)

    pool_id: Mapped[int | None] = mapped_column(sa.ForeignKey("pool.id", ondelete="SET NULL"), nullable=True)
    pool: Mapped["Pool | None"] = relationship("Pool", lazy="select")

    flow_cell_design_id: Mapped[int | None] = mapped_column(sa.ForeignKey("flow_cell_design.id", ondelete="SET NULL"), nullable=True)
    flow_cell_design: Mapped["FlowCellDesign | None"] = relationship("FlowCellDesign", lazy="select")

    num_m_requested_reads: Mapped[float | None] = mapped_column(sa.Float, nullable=True, default=None)
    comments: Mapped[list["TODOComment"]] = relationship("TODOComment", lazy="select", cascade="all, delete-orphan", order_by="TODOComment.timestamp_utc.desc()")

    # Planning board. All optional: the board only reads requests and pools, it never changes them.
    plan_stage: Mapped[PlanStage] = mapped_column(
        EnumColumn[PlanStage](PlanStage), nullable=False, default=PlanStage.AGREED.id,
        server_default=sa.text(str(PlanStage.AGREED.id)), name="plan_stage_id", key="plan_stage",
    )
    """Set by hand; only used while neither a request nor a pool is linked."""
    contact: Mapped[str | None] = mapped_column(sa.String(128), nullable=True, default=None)
    """Who it comes from, free text (a group, a person)."""
    submission_type: Mapped[SubmissionType | None] = mapped_column(
        EnumColumn[SubmissionType](SubmissionType), nullable=True, default=None, name="submission_type_id", key="submission_type",
    )
    """How it is expected to arrive (raw samples, pooled libraries), until a request says so."""
    library_type: Mapped[LibraryType | None] = mapped_column(
        EnumColumn[LibraryType](LibraryType), nullable=True, default=None, name="library_type_id", key="library_type",
    )
    num_samples: Mapped[int | None] = mapped_column(sa.Integer, nullable=True, default=None)
    expected_date: Mapped[date | None] = mapped_column(sa.Date, nullable=True, default=None)
    """When the samples or pool are expected to arrive."""
    next_step: Mapped[str | None] = mapped_column(sa.String(256), nullable=True, default=None)
    next_step_done: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    """Ticked off on the board; the to-do stays visible (crossed out) until it is removed or replaced."""
    hold_reason: Mapped[str | None] = mapped_column(sa.String(256), nullable=True, default=None)
    """Set while the card is on hold (e.g. waiting for qPCR, customer has not confirmed)."""

    seq_request_id: Mapped[int | None] = mapped_column(sa.ForeignKey("seq_request.id", ondelete="SET NULL"), nullable=True, default=None, index=True)
    seq_request:Mapped["SeqRequest | None"] = relationship("SeqRequest", lazy="select")

    timestamp_created_utc: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), server_default=sa.func.now(),
    )

    __table_args__ = (
        sa.Index(
            "trgm_pool_design_name_idx",
            sa.text("lower(name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
    )
