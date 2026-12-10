"""library read structure: per-library override of the protocol's read structure

Revision ID: b3f8a1d6c540
Revises: c7d2e9a4f381
Create Date: 2026-12-10 12:00:00.000000

Libraries without a known protocol (or whose protocol has no read structure) can carry their own.
Library.read_structure falls back to the protocol's when the column is null.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "b3f8a1d6c540"
down_revision: Union[str, Sequence[str], None] = "c7d2e9a4f381"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("library", sa.Column("read_structure", sa.String(length=256), nullable=True))


def downgrade() -> None:
    op.drop_column("library", "read_structure")
