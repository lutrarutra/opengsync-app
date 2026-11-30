"""pool design: planning board fields

Revision ID: a8c4e2f6b913
Revises: f3a91c5d7e20
Create Date: 2026-11-26 12:00:00.000000

Optional fields for planning pools that are only talked about (word of mouth) on the planning board.
All nullable or defaulted; existing pool designs count as agreed.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a8c4e2f6b913"
down_revision: Union[str, Sequence[str], None] = "f3a91c5d7e20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("pool_design", sa.Column("plan_stage_id", sa.SmallInteger(), nullable=False, server_default=sa.text("1")))
    op.add_column("pool_design", sa.Column("contact", sa.String(length=128), nullable=True))
    op.add_column("pool_design", sa.Column("submission_type_id", sa.SmallInteger(), nullable=True))
    op.add_column("pool_design", sa.Column("library_type_id", sa.SmallInteger(), nullable=True))
    op.add_column("pool_design", sa.Column("num_samples", sa.Integer(), nullable=True))
    op.add_column("pool_design", sa.Column("expected_date", sa.Date(), nullable=True))
    op.add_column("pool_design", sa.Column("next_step", sa.String(length=256), nullable=True))
    op.add_column("pool_design", sa.Column("next_step_done", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("pool_design", sa.Column("hold_reason", sa.String(length=256), nullable=True))
    op.add_column("pool_design", sa.Column("seq_request_id", sa.Integer(), nullable=True))
    op.add_column("pool_design", sa.Column("timestamp_created_utc", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.create_foreign_key(
        "fk_pool_design_seq_request_id", "pool_design", "seq_request", ["seq_request_id"], ["id"], ondelete="SET NULL",
    )
    op.create_index("ix_pool_design_seq_request_id", "pool_design", ["seq_request_id"])


def downgrade() -> None:
    op.drop_index("ix_pool_design_seq_request_id", table_name="pool_design")
    op.drop_constraint("fk_pool_design_seq_request_id", "pool_design", type_="foreignkey")
    for column in (
        "timestamp_created_utc", "seq_request_id", "hold_reason", "next_step_done", "next_step", "expected_date",
        "num_samples", "library_type_id", "submission_type_id", "contact", "plan_stage_id",
    ):
        op.drop_column("pool_design", column)
