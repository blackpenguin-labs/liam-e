"""merge mail rule provider actions and unsubscribe attempts

Revision ID: b33c2135fc3b
Revises: 440a58996f0c, c451886444e7
Create Date: 2026-12-22 09:39:10.909745

"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op


revision: str = 'b33c2135fc3b'
down_revision: str | Sequence[str] | None = ('440a58996f0c', 'c451886444e7')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
