"""Record when a proposal card was claimed

Revision ID: 3b7e9d4a1c60
Revises: 0fcfc4902c43
Create Date: 2026-12-26 20:10:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '3b7e9d4a1c60'
down_revision: str | Sequence[str] | None = '0fcfc4902c43'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('chat_message', sa.Column('claim_alive_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('chat_message', sa.Column('claim_kind', sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column('chat_message', 'claim_kind')
    op.drop_column('chat_message', 'claim_alive_at')
