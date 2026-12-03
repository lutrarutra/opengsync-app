from datetime import date, datetime, timezone
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .Base import Base
from .Pool import Pool
from ..categories import LibraryType
from ..core.EnumColumn import EnumColumn


if TYPE_CHECKING:
    from .FlowCellDesign import FlowCellDesign
    from .TODOComment import TODOComment

class PoolDesign(Base):
    __tablename__ = "pool_design"
    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(sa.String(Pool.name.type.length), nullable=False, index=True)

    cycles_r1: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    cycles_i1: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    cycles_i2: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    cycles_r2: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    """Cycles are None until set (e.g. a real pool put on the planning board)."""
    lanes: Mapped[list[int] | None] = mapped_column(postgresql.ARRAY(sa.SmallInteger), nullable=True, default=None)
    """Lanes planned for this pool when its flow cell design does not share lanes (1-based)."""
    position: Mapped[int | None] = mapped_column(sa.Integer, nullable=True, default=None)
    """Order on the planning board within its list (Design pools, or its flow cell); None sorts last."""

    pool_id: Mapped[int | None] = mapped_column(sa.ForeignKey("pool.id", ondelete="SET NULL"), nullable=True)
    pool: Mapped["Pool | None"] = relationship("Pool", lazy="select")

    flow_cell_design_id: Mapped[int | None] = mapped_column(sa.ForeignKey("flow_cell_design.id", ondelete="SET NULL"), nullable=True)
    flow_cell_design: Mapped["FlowCellDesign | None"] = relationship("FlowCellDesign", lazy="select")

    num_m_requested_reads: Mapped[float | None] = mapped_column(sa.Float, nullable=True, default=None)
    entries: Mapped[list["TODOComment"]] = relationship("TODOComment", lazy="select", cascade="all, delete-orphan", order_by="TODOComment.id")
    """Notes and to-dos on the planning board card, oldest first: a note has no task_status, a to-do has one
    (COMPLETED once ticked off)."""

    # Planning board. All optional: the request is the linked pool's.
    library_type: Mapped[LibraryType | None] = mapped_column(
        EnumColumn[LibraryType](LibraryType), nullable=True, default=None, name="library_type_id", key="library_type",
    )
    num_samples: Mapped[int | None] = mapped_column(sa.Integer, nullable=True, default=None)
    expected_date: Mapped[date | None] = mapped_column(sa.Date, nullable=True, default=None)
    """When the samples or pool are expected to arrive."""
    hold_reason: Mapped[str | None] = mapped_column(sa.String(256), nullable=True, default=None)
    """Set while the card is on hold (e.g. waiting for qPCR, customer has not confirmed)."""

    timestamp_created_utc: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), server_default=sa.func.now(),
    )

    __table_args__ = (
        sa.Index(
            "trgm_pool_design_name_idx",
            sa.text("lower(name) gin_trgm_ops"),
            postgresql_using="gin",
        ),
        # one card per LIMS pool: the planning board makes it on demand
        sa.Index("ix_pool_design_pool_id", "pool_id", unique=True, postgresql_where=sa.text("pool_id IS NOT NULL")),
    )
