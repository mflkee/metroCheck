"""Add precheck_runs.details and user index

Revision ID: s6u8w0x2y4z6
Revises: r5t7u9v1w3x5
Create Date: 2026-12-23 12:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 's6u8w0x2y4z6'
down_revision: str | None = 'r5t7u9v1w3x5'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'precheck_runs',
        sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_index('ix_precheck_runs_user', 'precheck_runs', ['user'])


def downgrade() -> None:
    op.drop_index('ix_precheck_runs_user', table_name='precheck_runs')
    op.drop_column('precheck_runs', 'details')
