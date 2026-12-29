"""merge routines and notification settings

Revision ID: 78f16761319f
Revises: a3c9b06ca72a, b3c8e41d7a96
Create Date: 2026-12-25 07:33:54.029623

"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op


revision: str = '78f16761319f'
down_revision: str | Sequence[str] | None = ('a3c9b06ca72a', 'b3c8e41d7a96')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
