"""merge routines and web push subscriptions

Revision ID: a3c9b06ca72a
Revises: 72e83170b75d, a1f5dae84d6e
Create Date: 2026-12-24 21:52:29.745605

"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op


revision: str = 'a3c9b06ca72a'
down_revision: str | Sequence[str] | None = ('72e83170b75d', 'a1f5dae84d6e')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
