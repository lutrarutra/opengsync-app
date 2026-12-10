"""value change: dated history of measured values (Qubit, fragment size, Bioanalyzer report)

Revision ID: c7d2e9a4f381
Revises: a8c4e2f6b913
Create Date: 2026-12-03 12:00:00.000000

Measurements were only stored as the latest value on pools, libraries, samples and lanes, so they had no date.
From now on the status-tracking flush hook (opengsync_db.transitions.tracking) also records changes to them, under
the operation run that made them. Earlier measurements have no history.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c7d2e9a4f381"
down_revision: Union[str, Sequence[str], None] = "a8c4e2f6b913"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "value_change",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("operation_run.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_type", sa.String(64), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("attribute", sa.String(64), nullable=False),
        sa.Column("old_value", sa.String(64), nullable=True),
        sa.Column("new_value", sa.String(64), nullable=True),
        sa.Column("timestamp_utc", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
    )
    op.create_index("ix_value_change_run_id", "value_change", ["run_id"])
    op.create_index("ix_value_change_entity_timestamp", "value_change", ["entity_type", "entity_id", "timestamp_utc"])


def downgrade() -> None:
    op.drop_index("ix_value_change_entity_timestamp", table_name="value_change")
    op.drop_index("ix_value_change_run_id", table_name="value_change")
    op.drop_table("value_change")
