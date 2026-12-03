"""pool design: planning board fields

Revision ID: a8c4e2f6b913
Revises: f3a91c5d7e20
Create Date: 2026-11-26 12:00:00.000000

Planning board: optional fields for pools that are only talked about (word of mouth), cycles optional
(a real pool dragged onto the board has none until someone sets them), and the experiment a flow cell
design became.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "a8c4e2f6b913"
down_revision: Union[str, Sequence[str], None] = "f3a91c5d7e20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("pool_design", sa.Column("library_type_id", sa.SmallInteger(), nullable=True))
    op.add_column("pool_design", sa.Column("num_samples", sa.Integer(), nullable=True))
    op.add_column("pool_design", sa.Column("expected_date", sa.Date(), nullable=True))
    op.add_column("pool_design", sa.Column("hold_reason", sa.String(length=256), nullable=True))
    op.add_column("pool_design", sa.Column("timestamp_created_utc", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    for column in ("cycles_r1", "cycles_i1", "cycles_i2", "cycles_r2"):
        op.alter_column("pool_design", column, existing_type=sa.SmallInteger(), nullable=True)

    op.add_column("flow_cell_design", sa.Column("experiment_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_flow_cell_design_experiment_id", "flow_cell_design", "experiment", ["experiment_id"], ["id"], ondelete="SET NULL",
    )
    op.create_index("ix_flow_cell_design_experiment_id", "flow_cell_design", ["experiment_id"], unique=True)
    op.add_column("flow_cell_design", sa.Column("shared_lanes", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("pool_design", sa.Column("lanes", postgresql.ARRAY(sa.SmallInteger()), nullable=True))
    op.add_column("pool_design", sa.Column("position", sa.Integer(), nullable=True))

    # one card per LIMS pool (cards are made on demand); older duplicates keep the oldest card's link
    op.execute(
        "UPDATE pool_design SET pool_id = NULL WHERE pool_id IS NOT NULL AND id NOT IN "
        "(SELECT min(id) FROM pool_design WHERE pool_id IS NOT NULL GROUP BY pool_id)"
    )
    op.create_index(
        "ix_pool_design_pool_id", "pool_design", ["pool_id"], unique=True, postgresql_where=sa.text("pool_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_pool_design_pool_id", table_name="pool_design")
    op.drop_column("pool_design", "position")
    op.drop_column("pool_design", "lanes")
    op.drop_column("flow_cell_design", "shared_lanes")
    op.drop_index("ix_flow_cell_design_experiment_id", table_name="flow_cell_design")
    op.drop_constraint("fk_flow_cell_design_experiment_id", "flow_cell_design", type_="foreignkey")
    op.drop_column("flow_cell_design", "experiment_id")
    for column in ("cycles_r1", "cycles_i1", "cycles_i2", "cycles_r2"):
        op.execute(f"UPDATE pool_design SET {column} = 0 WHERE {column} IS NULL")
        op.alter_column("pool_design", column, existing_type=sa.SmallInteger(), nullable=False)

    for column in (
        "timestamp_created_utc", "hold_reason", "expected_date",
        "num_samples", "library_type_id",
    ):
        op.drop_column("pool_design", column)
