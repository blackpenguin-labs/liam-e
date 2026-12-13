"""require fresh consent for unreconciled preference grants

Revision ID: a7ccf835debf
Revises: 5d8865caf72b
Create Date: 2026-12-13 10:42:27.125889

"""
from collections.abc import Sequence

from alembic import op


revision: str = 'a7ccf835debf'
down_revision: str | Sequence[str] | None = '5d8865caf72b'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SELECT pg_advisory_xact_lock(380038)")
    # Revision 5d8865caf72b reconciles the grants from the legacy flags while they still carry meaning
    # and says so for this transaction. A database that reached it through an earlier draft (which
    # forced the flags off without reconciling) cannot tell an active grant from one kept after an
    # opt-out: every grant ends there, with its suggestion activation and the turns that loaded
    # preferences, and the owner opts in again.
    op.execute("""
        DO $$
        BEGIN
            IF coalesce(current_setting('liam.preference_grants_reconciled', true), '') <> 'on' THEN
                IF EXISTS (SELECT 1 FROM personalization_settings WHERE preferences_recipient IS NOT NULL) THEN
                    UPDATE chat_context SET revoked = true
                        WHERE preferences_enabled AND NOT revoked AND preference_revision_ids_json <> '[]';
                END IF;
                PERFORM set_config('liam.preference_writer', 'recipient', true);
                UPDATE personalization_settings SET preferences_recipient = NULL, suggestion_recipient = NULL,
                    suggestion_activation = NULL, suggestion_activated_at = NULL, version = version + 1
                    WHERE preferences_recipient IS NOT NULL OR suggestion_recipient IS NOT NULL;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    pass
