"""keep the legacy preference flags off

Revision ID: 5d8865caf72b
Revises: 38dd36890196
Create Date: 2026-12-13 10:03:47.645235

"""
from collections.abc import Sequence

from alembic import op


revision: str = '5d8865caf72b'
down_revision: str | Sequence[str] | None = '38dd36890196'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SELECT pg_advisory_xact_lock(380038)")
    # Earlier drafts of 41d0babf1b41 installed a trigger and labelled turns; a database stamped with
    # them is brought to the same state as a fresh one.
    op.execute("DROP TRIGGER IF EXISTS personalization_legacy_opt_out ON personalization_settings")
    op.execute("DROP FUNCTION IF EXISTS personalization_legacy_opt_out()")
    # Earlier drafts kept a recipient when a switch was turned off (only the flag was cleared). Where
    # the flags still carry meaning (no writer trigger yet), a recipient whose flag is off cannot be
    # told from a withdrawn grant: it is cleared, with the suggestion activation, and the turns that
    # loaded preferences end. The owner opts in again.
    op.execute("""
        DO $$
        DECLARE cleared integer;
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'personalization_settings'::regclass
                           AND tgname = 'personalization_legacy_writer') THEN
                -- Tells revision a7ccf835debf that the grants were reconciled from meaningful flags.
                PERFORM set_config('liam.preference_grants_reconciled', 'on', true);
                UPDATE personalization_settings SET preferences_recipient = NULL
                    WHERE NOT use_preferences AND preferences_recipient IS NOT NULL;
                GET DIAGNOSTICS cleared = ROW_COUNT;
                IF cleared > 0 THEN
                    UPDATE chat_context SET revoked = true
                        WHERE preferences_enabled AND NOT revoked AND preference_revision_ids_json <> '[]';
                END IF;
                UPDATE personalization_settings SET suggestion_recipient = NULL, suggestion_activation = NULL,
                    suggestion_activated_at = NULL
                    WHERE NOT suggest_preferences AND suggestion_recipient IS NOT NULL;
            END IF;
        END
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS personalization_legacy_writer ON personalization_settings")
    # The earlier draft's backfill wrote the literal `mistral` for turns it could not prove; those
    # labels become unknown. Recipients recorded by a turn itself name an origin and stay.
    op.execute("UPDATE chat_context SET preference_recipient = NULL WHERE preference_recipient = 'mistral'")
    # The code before the recipient binding reads only the legacy flags, with whatever endpoint it is
    # configured for, so they stay false from here on and no grant shows there.
    op.execute("UPDATE personalization_settings SET use_preferences = false, suggest_preferences = false")
    # During a rolling upgrade an older API may still write the row. Its intent cannot be read from
    # the legacy flags (they are always false here), so any write without the recipient-writer marker
    # (`set_config('liam.preference_writer', 'recipient', true)`, set by the newer accessor) ends
    # every grant and the turns that loaded preferences: an opt-out made there is honoured, an opt-in
    # made there asks again.
    op.execute("""
        CREATE OR REPLACE FUNCTION personalization_legacy_writer() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND coalesce(current_setting('liam.preference_writer', true), '') <> 'recipient' THEN
                IF OLD.preferences_recipient IS NOT NULL THEN
                    UPDATE chat_context SET revoked = true
                        WHERE preferences_enabled AND NOT revoked AND preference_revision_ids_json <> '[]';
                END IF;
                NEW.preferences_recipient := NULL;
                NEW.suggestion_recipient := NULL;
                NEW.suggestion_activation := NULL;
                NEW.suggestion_activated_at := NULL;
            END IF;
            NEW.use_preferences := false;
            NEW.suggest_preferences := false;
            RETURN NEW;
        END
        $$
    """)
    op.execute("CREATE TRIGGER personalization_legacy_writer BEFORE INSERT OR UPDATE ON personalization_settings "
               "FOR EACH ROW EXECUTE FUNCTION personalization_legacy_writer()")


def downgrade() -> None:
    op.execute("SELECT pg_advisory_xact_lock(380038)")
    op.execute("DROP TRIGGER IF EXISTS personalization_legacy_writer ON personalization_settings")
    op.execute("DROP FUNCTION IF EXISTS personalization_legacy_writer()")
    # Keep the grants readable from the flags, as the revision below expects, so a later upgrade
    # tells an active grant from an opt-out.
    op.execute("UPDATE personalization_settings SET use_preferences = preferences_recipient IS NOT NULL, "
               "suggest_preferences = suggestion_recipient IS NOT NULL")
