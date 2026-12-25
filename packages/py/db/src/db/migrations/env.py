"""Alembic environment configured for async SQLAlchemy (asyncpg) + SQLModel.

The connection URL is taken from db settings (``DATABASE_URL``, normalized
to the asyncpg driver) rather than alembic.ini, and ``target_metadata`` is
``SQLModel.metadata`` populated by importing every model module. Autogenerate only diffs the
tables those models declare (``db.schema_filter``), so tables a library or extension owns are left
alone.

The migration set is one independent branch per capability that owns a table (each rooted at
``down_revision = None`` and labelled with the capability id), so it may have several heads:
upgrade to ``heads``, never ``head``.
"""

import asyncio
from logging.config import fileConfig

import db.models  # noqa: F401  (import populates SQLModel.metadata)
from alembic import context
from alembic.autogenerate import comparators, rewriter
from alembic.operations import ops
from db import metadata as target_metadata
from db.migrations import row_triggers  # noqa: F401 (register the model trigger comparator and renderer)
from db.schema_filter import include_object
from env.db import env
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy import CheckConstraint, String, inspect, pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Several processes can upgrade at once, such as API instances that each migrate as they start. This
# Postgres advisory lock makes them take turns, so the later ones find the database already upgraded.
MIGRATION_LOCK_KEY = int.from_bytes(b"migrate")

config = context.config
# ConfigParser must unescape literal percent signs before SQLAlchemy decodes the URL.
config.set_main_option("sqlalchemy.url", env.async_database_url.replace("%", "%%"))

# Not `fileConfig`'s default, which disables every logger that exists already: `cli migrations` and
# the migration tests run this in a process whose own loggers would then go silent.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


@comparators.dispatch_for("table")
def compare_removed_checks(autogen_context, modify_ops, schema, name, reflected, model):
    """Autogenerate misses removed CHECKs; this repo forbids hand-edited migrations.

    Only a table whose model declares no CHECK at all gets drops. Removing one of several
    CHECKs from a model is not detected: unnamed constraints cannot be matched safely.
    """
    if (model is None or reflected is None
            or not include_object(reflected, name, "table", True, model)
            or any(isinstance(c, CheckConstraint) for c in model.constraints)):
        return
    for check in inspect(autogen_context.connection).get_check_constraints(name, schema=schema):
        constraint = CheckConstraint(check["sqltext"], name=check["name"])
        reflected.append_constraint(constraint)
        modify_ops.ops.append(ops.DropConstraintOp.from_constraint(constraint))


mail_downgrade = rewriter.Rewriter()

# One identity per rule, mail and provider action, collapsed from every rule version's run. An
# uncertain, dispatched or observed outcome wins over every skip; a historical permission skip may
# have followed a dispatch and stays blocked. Only an unsupported or stale skip, which the old code
# recorded strictly before dispatch, and a still-pending claim remain undispatched.
RULE_ACTION_BACKFILL = """
    WITH entries AS (
        SELECT run.id AS run_id, run.rule_id, run.message_id, run.rule_version, entry.key AS kind, entry.value AS status
        FROM mail_rule_run AS run
        CROSS JOIN LATERAL jsonb_each_text(CASE WHEN jsonb_typeof(run.provider_results_json::jsonb) = 'object'
                                                THEN run.provider_results_json::jsonb ELSE '{}'::jsonb END) AS entry
        WHERE entry.key IN ('mark_read', 'mark_unread', 'archive')
    ), ranked AS (
        SELECT entries.*, CASE
            WHEN status = 'done' THEN 2
            WHEN status IN ('partial_permission', 'partial', 'reconciled_permission', 'reconciled') THEN 3
            WHEN status = 'skipped_permission' THEN 4
            WHEN status = 'pending' THEN 5
            WHEN status = 'skipped_unsupported' THEN 6
            WHEN status = 'skipped_stale' THEN 7
            ELSE 1 END AS rank
        FROM entries
    )
    INSERT INTO mail_rule_action (id, rule_id, message_id, kind, run_id, status, dispatched, created_at, updated_at)
    SELECT DISTINCT ON (rule_id, message_id, kind) gen_random_uuid()::text, rule_id, message_id, kind, run_id,
           CASE WHEN rank = 1 THEN 'unknown' ELSE status END, rank < 5, now(), now()
    FROM ranked
    ORDER BY rule_id, message_id, kind, rank, rule_version DESC, run_id
"""


@mail_downgrade.rewrites(ops.CreateTableOp)
def backfill_rule_actions(context, revision, operation):
    """Generate the conservative per-action backfill from existing rule runs."""
    if operation.table_name != "mail_rule_action":
        return operation
    return [operation, ops.ExecuteSQLOp(RULE_ACTION_BACKFILL)]


RULE_CONDITIONS = ("sender_address", "sender_domain", "subject_contains", "recipient")


@mail_downgrade.rewrites(ops.AlterColumnOp)
def convert_rule_conditions(context, revision, operation):
    """Keep each legacy literal intact and refuse a downgrade that changes a rule."""
    key = operation.column_name
    if operation.table_name != "mail_rule" or key not in RULE_CONDITIONS:
        return operation
    if isinstance(operation.existing_type, String) and isinstance(operation.modify_type, JSONB):
        return ops.ExecuteSQLOp(f"""
            ALTER TABLE mail_rule ALTER COLUMN {key} TYPE JSONB
                USING CASE WHEN {key} = '' THEN '[]'::jsonb ELSE jsonb_build_array({key}) END,
                ALTER COLUMN {key} SET DEFAULT '[]'::jsonb
        """)
    if isinstance(operation.existing_type, JSONB) and isinstance(operation.modify_type, String):
        return [ops.ExecuteSQLOp("LOCK TABLE mail_rule IN ACCESS EXCLUSIVE MODE"),
                ops.ExecuteSQLOp(f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM mail_rule WHERE jsonb_array_length({key}) > 1) THEN RAISE EXCEPTION 'Cannot downgrade rules with multiple values'; END IF; END $$"),
                ops.ExecuteSQLOp(f"ALTER TABLE mail_rule ALTER COLUMN {key} DROP DEFAULT, ALTER COLUMN {key} TYPE VARCHAR USING COALESCE({key}->>0, '')")]
    return operation


@mail_downgrade.rewrites(ops.DropColumnOp)
def rewrite_data_handoffs(context, revision, operation):
    """Generate data handoffs for rule labels and the IMAP downgrade."""
    if operation.table_name == "mail_rule" and operation.column_name in {"newsletter", *("except_" + key for key in RULE_CONDITIONS)}:
        key = operation.column_name
        used = key if key == "newsletter" else f"jsonb_array_length({key}) > 0"
        return [ops.ExecuteSQLOp("LOCK TABLE mail_rule IN ACCESS EXCLUSIVE MODE"),
                ops.ExecuteSQLOp(f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM mail_rule WHERE {used}) THEN RAISE EXCEPTION 'Cannot downgrade rules with {key}'; END IF; END $$"), operation]
    if (operation.table_name, operation.column_name) == ("mail_rule", "label_id"):
        return [ops.ExecuteSQLOp("UPDATE mail_rule SET label_ids = jsonb_build_array(label_id) WHERE label_id IS NOT NULL"), operation]
    if (operation.table_name, operation.column_name) == ("mail_rule", "label_ids"):
        return [ops.ExecuteSQLOp("DO $$ BEGIN IF EXISTS (SELECT 1 FROM mail_rule WHERE jsonb_array_length(label_ids) > 1) THEN RAISE EXCEPTION 'Cannot downgrade rules with multiple labels'; END IF; END $$"),
                ops.ExecuteSQLOp("UPDATE mail_rule SET label_id = label_ids->>0"), operation]
    if (operation.table_name, operation.column_name) != ("mail_message", "imap_uidvalidity"):
        return operation
    # Take the column drop's lock before reading the rows. An in-flight insight writer
    # holds a share lock on its mail until its new cache entry commits.
    return [ops.ExecuteSQLOp("LOCK TABLE mail_message IN ACCESS EXCLUSIVE MODE"), ops.ExecuteSQLOp("""
        UPDATE mail_message AS hidden
        SET folder = 'INBOX', provider_uid = split_part(hidden.provider_uid, ':', 2)
        FROM mail_sync_state AS state JOIN mail_account AS account ON account.id = state.account_id
        WHERE account.provider = 'imap' AND hidden.account_id = account.id AND hidden.folder = 'IMAP_DELETED'
          AND hidden.provider_uid ~ '^[0-9]+:[0-9]+$'
          AND hidden.imap_uidvalidity = split_part(hidden.provider_uid, ':', 1)
          AND hidden.imap_uidvalidity = split_part(state.cursor, ':', 1)
          AND NOT EXISTS (SELECT 1 FROM mail_message AS current
                          WHERE current.account_id = hidden.account_id AND current.folder = 'INBOX'
                            AND current.provider_uid = split_part(hidden.provider_uid, ':', 2))
    """), ops.ExecuteSQLOp("""
        WITH archived AS (
            DELETE FROM mail_message AS mail USING mail_account AS account
            WHERE mail.account_id = account.id AND account.provider = 'imap'
              AND (mail.folder = 'IMAP_RETIRED' OR (mail.folder = 'ARCHIVE'
                   AND (mail.provider_uid LIKE 'retired:%' OR mail.provider_uid LIKE 'inbox:%')))
            RETURNING mail.id, mail.account_id, mail.connector_alias_ids, mail.subject, mail.sender,
                      mail.sender_address, mail.recipients_json, mail.cc_json, mail.snippet, mail.body_text,
                      mail.internal_date, mail.is_read, mail.is_flagged, mail.attachments_json, mail.has_attachments
        ), links AS (
            SELECT link.id, archived.account_id, (to_jsonb(archived) - ARRAY['id','account_id','connector_alias_ids'])::text AS content
            FROM archived CROSS JOIN LATERAL unnest(array_prepend(archived.id, archived.connector_alias_ids)) AS link(id)
        ), cleared AS (
            DELETE FROM mail_insight WHERE message_id IN (SELECT id FROM links)
        )
        INSERT INTO mail_reference_snapshot (id, account_id, content_json)
        SELECT id, account_id, content FROM links
        ON CONFLICT (id) DO NOTHING
    """), operation]




@mail_downgrade.rewrites(ops.DropTableOp)
def remove_google_export_archive(context, revision, operation):
    """Remove export history when rolling back past the export feature."""
    if operation.table_name != "google_task_export":
        return operation
    return [ops.ExecuteSQLOp("DROP TABLE IF EXISTS google_task_export_attempt_archive"), operation]


@mail_downgrade.rewrites(ops.DropIndexOp)
def archive_google_export_attempts(context, revision, operation):
    """Keep one old-schema claim per occurrence, with its earlier receipts recoverable."""
    if operation.index_name != "uq_google_task_export_attempt":
        return operation
    return [
        ops.ExecuteSQLOp("LOCK TABLE google_task_export IN ACCESS EXCLUSIVE MODE"),
        ops.ExecuteSQLOp("""
            CREATE TABLE google_task_export_attempt_archive AS
            SELECT live.*
            FROM google_task_export AS live
            WHERE live.status = 'gone' OR EXISTS (
                SELECT 1 FROM google_task_export AS sibling
                WHERE (sibling.account_key, sibling.list_id, sibling.occurrence_id) =
                      (live.account_key, live.list_id, live.occurrence_id)
                  AND sibling.attempt <> live.attempt
            )
        """),
        ops.ExecuteSQLOp("""
            DELETE FROM google_task_export AS live
            USING google_task_export_attempt_archive AS newer
            WHERE (newer.account_key, newer.list_id, newer.occurrence_id) =
                  (live.account_key, live.list_id, live.occurrence_id)
              AND newer.attempt > live.attempt
        """),
        ops.ExecuteSQLOp("UPDATE google_task_export SET status = 'done' WHERE status = 'gone'"),
        operation,
    ]


@mail_downgrade.rewrites(ops.CreateIndexOp)
def restore_google_export_attempts(context, revision, operation):
    """Restore archived write IDs before recreating the attempt constraint.

    A trigram index gets its extension first: autogenerate cannot see extensions. ``pg_trgm`` is a
    trusted contrib module, so the database owner may create it. Where it is missing or refused,
    the statement fails and the whole revision rolls back. A downgrade leaves the extension in place.
    """
    if "gin_trgm_ops" in (operation.kw.get("postgresql_ops") or {}).values():
        return [ops.ExecuteSQLOp("CREATE EXTENSION IF NOT EXISTS pg_trgm"), operation]
    if operation.index_name != "uq_google_task_export_attempt":
        return operation
    return [
        ops.ExecuteSQLOp("""
            DO $$
            BEGIN
                IF to_regclass('google_task_export_attempt_archive') IS NOT NULL THEN
                    UPDATE google_task_export AS live
                    SET attempt = saved.attempt,
                        status = CASE WHEN saved.status = 'gone' AND live.status = 'done'
                                      THEN 'gone' ELSE live.status END
                    FROM google_task_export_attempt_archive AS saved
                    WHERE live.write_id = saved.write_id;

                    INSERT INTO google_task_export (
                        write_id, account_key, list_id, occurrence_id, occurrence_version, series_version,
                        title, due, provider_task_id, status, created_at, attempt
                    )
                    SELECT write_id, account_key, list_id, occurrence_id, occurrence_version, series_version,
                           title, due, provider_task_id, status, created_at, attempt
                    FROM google_task_export_attempt_archive AS saved
                    WHERE NOT EXISTS (SELECT 1 FROM google_task_export AS live WHERE live.write_id = saved.write_id);

                    DROP TABLE google_task_export_attempt_archive;
                END IF;
            END;
            $$
        """),
        operation,
    ]


def drop_generated_columns_first(context, revision, directives):
    """Drop a stored generated column before another one is added to the same table.

    Postgres keeps the values of a dropped column in every row until the table is next rewritten,
    and adding a stored generated column rewrites it. In this order that rewrite frees the space;
    the other way round it stays taken. A generated column holds nothing a later step could need.
    """
    def generated(column):
        return column.computed is not None

    for script in directives:
        for container in (*script.upgrade_ops_list, *script.downgrade_ops_list):
            for table in container.ops:
                if not isinstance(table, ops.ModifyTableOps) or not any(
                        isinstance(op, ops.AddColumnOp) and generated(op.column) for op in table.ops):
                    continue
                dropped = {op.column_name for op in table.ops if isinstance(op, ops.DropColumnOp) and generated(op.to_column())}
                first = [op for op in table.ops if isinstance(op, ops.DropIndexOp) and op._reverse is not None
                         and {getattr(column, "name", column) for column in op._reverse.columns} <= dropped]
                first += [op for op in table.ops if isinstance(op, ops.DropColumnOp) and op.column_name in dropped]
                table.ops[:] = first + [op for op in table.ops if not any(op is moved for moved in first)]


def run_migrations_offline() -> None:
    context.configure(
        url=env.async_database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_object=include_object,
        process_revision_directives=mail_downgrade.chain(drop_generated_columns_first),
    )
    with context.begin_transaction():
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
        context.run_migrations()


async def run_async_migrations() -> None:
    section = config.get_section(config.config_ini_section, {})
    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
