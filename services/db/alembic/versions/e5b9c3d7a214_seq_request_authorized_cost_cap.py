"""seq request authorized cost cap: cost on the sequencing authorization form, entered on review

Revision ID: e5b9c3d7a214
Revises: d4e7a2c9b815
Create Date: 2026-12-11 12:00:00.000000

The review step "Check Sequencing Authorization Form" can only be checked with the form uploaded and its cost
entered (0 if the form names none). Requests reviewed earlier have no cost, so their step shows as unchecked.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "e5b9c3d7a214"
down_revision: Union[str, Sequence[str], None] = "d4e7a2c9b815"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("seq_request", sa.Column("authorized_cost_cap", sa.Numeric(12, 2), nullable=True))
    op.create_check_constraint("ck_seq_request_authorized_cost_cap_non_negative", "seq_request", "authorized_cost_cap >= 0")


def downgrade() -> None:
    op.drop_constraint("ck_seq_request_authorized_cost_cap_non_negative", "seq_request", type_="check")
    op.drop_column("seq_request", "authorized_cost_cap")
