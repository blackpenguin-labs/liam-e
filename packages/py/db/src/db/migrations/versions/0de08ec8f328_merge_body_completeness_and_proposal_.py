"""merge body completeness and proposal claim time

Revision ID: 0de08ec8f328
Revises: 3b7e9d4a1c60, e58a78527ac0
Create Date: 2026-12-27 14:50:55.966369

"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op


revision: str = '0de08ec8f328'
down_revision: str | Sequence[str] | None = ('3b7e9d4a1c60', 'e58a78527ac0')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
