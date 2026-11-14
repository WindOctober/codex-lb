"""add tenant-scoped Codex session persistence

Revision ID: 20260719_000000_add_codex_session_persistence
Revises: 20260714_000000_add_request_log_cache_write_tokens
Create Date: 2026-07-19 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection

revision = "20260719_000000_add_codex_session_persistence"
down_revision = "20260714_000000_add_request_log_cache_write_tokens"
branch_labels = None
depends_on = None


_LEGACY_STICKY_TENANT_ID = "legacy:shared"
_STICKY_TABLE = "sticky_sessions"
_STICKY_TEMP_TABLE = "sticky_sessions__tenant_scoped"

_ENUMS: dict[str, tuple[str, ...]] = {
    "codex_session_routing_class": ("unestablished", "non_kyc", "kyc"),
    "codex_thread_activity_status": ("inference_active", "recently_seen", "idle", "ended", "unavailable"),
    "codex_turn_decision_state": ("pending", "complete"),
    "codex_turn_risk_verdict": ("ordinary", "risky", "indeterminate"),
}


def _has_table(connection: Connection, table_name: str) -> bool:
    return sa.inspect(connection).has_table(table_name)


def _columns(connection: Connection, table_name: str) -> set[str]:
    if not _has_table(connection, table_name):
        return set()
    return {
        str(column["name"])
        for column in sa.inspect(connection).get_columns(table_name)
        if column.get("name") is not None
    }


def _indexes(connection: Connection, table_name: str) -> set[str]:
    if not _has_table(connection, table_name):
        return set()
    return {
        str(index["name"]) for index in sa.inspect(connection).get_indexes(table_name) if index.get("name") is not None
    }


def _primary_key_columns(connection: Connection, table_name: str) -> list[str]:
    if not _has_table(connection, table_name):
        return []
    constraint = sa.inspect(connection).get_pk_constraint(table_name) or {}
    return [str(column) for column in constraint.get("constrained_columns") or ()]


def _enum_type(connection: Connection, name: str) -> sa.Enum:
    values = _ENUMS[name]
    if connection.dialect.name == "postgresql":
        return postgresql.ENUM(*values, name=name, create_type=False)
    return sa.Enum(*values, name=name)


def _sticky_kind_type(connection: Connection) -> sa.Enum:
    values = ("codex_session", "sticky_thread", "prompt_cache")
    if connection.dialect.name == "postgresql":
        return postgresql.ENUM(*values, name="sticky_session_kind", create_type=False)
    return sa.Enum(*values, name="sticky_session_kind")


def _ensure_postgresql_enum_types(connection: Connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    for name, values in _ENUMS.items():
        postgresql.ENUM(*values, name=name).create(connection, checkfirst=True)
    postgresql.ENUM(
        "codex_session",
        "sticky_thread",
        "prompt_cache",
        name="sticky_session_kind",
    ).create(connection, checkfirst=True)


def _create_sticky_table(connection: Connection, table_name: str) -> None:
    op.create_table(
        table_name,
        sa.Column(
            "tenant_id",
            sa.String(255),
            primary_key=True,
            nullable=False,
            server_default=sa.text(f"'{_LEGACY_STICKY_TENANT_ID}'"),
        ),
        sa.Column("key", sa.String(), primary_key=True, nullable=False),
        sa.Column(
            "kind",
            _sticky_kind_type(connection),
            primary_key=True,
            nullable=False,
            server_default=sa.text("'sticky_thread'"),
        ),
        sa.Column(
            "account_id",
            sa.String(),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def _ensure_index(
    connection: Connection,
    table_name: str,
    index_name: str,
    columns: list[str | sa.TextClause],
) -> None:
    if index_name not in _indexes(connection, table_name):
        op.create_index(index_name, table_name, columns, unique=False)


def _canonicalize_postgresql_sticky_constraint_names(connection: Connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    inspector = sa.inspect(connection)
    primary_key = inspector.get_pk_constraint(_STICKY_TABLE) or {}
    primary_key_name = primary_key.get("name")
    account_foreign_key = next(
        (
            foreign_key
            for foreign_key in inspector.get_foreign_keys(_STICKY_TABLE)
            if list(foreign_key.get("constrained_columns") or ()) == ["account_id"]
            and foreign_key.get("referred_table") == "accounts"
        ),
        None,
    )
    account_foreign_key_name = None if account_foreign_key is None else account_foreign_key.get("name")
    if not primary_key_name or not account_foreign_key_name:
        raise RuntimeError("rebuilt sticky_sessions constraints could not be identified")

    quote = connection.dialect.identifier_preparer.quote
    for current_name, canonical_name in (
        (str(primary_key_name), "sticky_sessions_pkey"),
        (str(account_foreign_key_name), "sticky_sessions_account_id_fkey"),
    ):
        if current_name == canonical_name:
            continue
        op.execute(
            sa.text(
                f"ALTER TABLE {quote(_STICKY_TABLE)} RENAME CONSTRAINT {quote(current_name)} TO {quote(canonical_name)}"
            )
        )


def _scope_sticky_sessions(connection: Connection) -> None:
    target_primary_key = ["tenant_id", "key", "kind"]
    if not _has_table(connection, _STICKY_TABLE):
        _create_sticky_table(connection, _STICKY_TABLE)
    elif (
        "tenant_id" not in _columns(connection, _STICKY_TABLE)
        or _primary_key_columns(connection, _STICKY_TABLE) != target_primary_key
    ):
        if _has_table(connection, _STICKY_TEMP_TABLE):
            raise RuntimeError(f"temporary migration table already exists: {_STICKY_TEMP_TABLE}")
        source_has_tenant = "tenant_id" in _columns(connection, _STICKY_TABLE)
        _create_sticky_table(connection, _STICKY_TEMP_TABLE)
        source_tenant = (
            "COALESCE(NULLIF(tenant_id, ''), :legacy_tenant_id)" if source_has_tenant else ":legacy_tenant_id"
        )
        op.execute(
            sa.text(
                f"""
                INSERT INTO {_STICKY_TEMP_TABLE}
                    (tenant_id, key, kind, account_id, created_at, updated_at)
                SELECT {source_tenant}, key, kind, account_id, created_at, updated_at
                FROM {_STICKY_TABLE}
                """
            ).bindparams(legacy_tenant_id=_LEGACY_STICKY_TENANT_ID)
        )
        op.drop_table(_STICKY_TABLE)
        op.rename_table(_STICKY_TEMP_TABLE, _STICKY_TABLE)
        _canonicalize_postgresql_sticky_constraint_names(connection)

    op.execute(
        sa.text(
            f"""
            UPDATE {_STICKY_TABLE}
            SET tenant_id = :legacy_tenant_id
            WHERE tenant_id IS NULL OR tenant_id = ''
            """
        ).bindparams(legacy_tenant_id=_LEGACY_STICKY_TENANT_ID)
    )
    _ensure_index(connection, _STICKY_TABLE, "idx_sticky_account", ["account_id"])
    _ensure_index(
        connection,
        _STICKY_TABLE,
        "idx_sticky_kind_updated_at",
        ["kind", sa.text("updated_at DESC")],
    )
    _ensure_index(
        connection,
        _STICKY_TABLE,
        "idx_sticky_tenant_kind_updated_at",
        ["tenant_id", "kind", sa.text("updated_at DESC")],
    )


def _create_codex_session_tables(connection: Connection) -> None:
    if not _has_table(connection, "codex_session_policies"):
        op.create_table(
            "codex_session_policies",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_scope", sa.String(128), nullable=False),
            sa.Column("root_identity_key", sa.String(128), nullable=False),
            sa.Column(
                "routing_class",
                _enum_type(connection, "codex_session_routing_class"),
                nullable=False,
                server_default=sa.text("'unestablished'"),
            ),
            sa.Column("routing_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("established_account_id", sa.String(), nullable=True),
            sa.Column("established_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(
                ["established_account_id"],
                ["accounts.id"],
                ondelete="SET NULL",
            ),
            sa.UniqueConstraint(
                "id",
                "tenant_scope",
                name="uq_codex_session_policy_id_tenant",
            ),
            sa.UniqueConstraint(
                "tenant_scope",
                "root_identity_key",
                name="uq_codex_session_policy_tenant_root",
            ),
        )

    if not _has_table(connection, "codex_session_aliases"):
        op.create_table(
            "codex_session_aliases",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("session_policy_id", sa.String(36), nullable=False),
            sa.Column("tenant_scope", sa.String(128), nullable=False),
            sa.Column("alias_kind", sa.String(64), nullable=False),
            sa.Column("alias_key", sa.String(128), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(
                ["session_policy_id", "tenant_scope"],
                ["codex_session_policies.id", "codex_session_policies.tenant_scope"],
                name="fk_codex_session_alias_policy_tenant",
                ondelete="CASCADE",
            ),
            sa.UniqueConstraint(
                "tenant_scope",
                "alias_kind",
                "alias_key",
                name="uq_codex_session_alias_tenant_kind_key",
            ),
        )

    if not _has_table(connection, "codex_thread_activities"):
        op.create_table(
            "codex_thread_activities",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("session_policy_id", sa.String(36), nullable=False),
            sa.Column("thread_identity_key", sa.String(128), nullable=False),
            sa.Column("parent_thread_identity_key", sa.String(128), nullable=True),
            sa.Column("thread_source", sa.String(128), nullable=True),
            sa.Column(
                "status",
                _enum_type(connection, "codex_thread_activity_status"),
                nullable=False,
                server_default=sa.text("'recently_seen'"),
            ),
            sa.Column("activity_generation", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("active_turn_identity_key", sa.String(128), nullable=True),
            sa.Column(
                "status_observed_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(
                ["session_policy_id"],
                ["codex_session_policies.id"],
                ondelete="CASCADE",
            ),
            sa.UniqueConstraint(
                "id",
                "session_policy_id",
                name="uq_codex_thread_activity_id_session",
            ),
            sa.UniqueConstraint(
                "session_policy_id",
                "thread_identity_key",
                name="uq_codex_thread_activity_session_thread",
            ),
        )

    if not _has_table(connection, "codex_turn_risk_decisions"):
        op.create_table(
            "codex_turn_risk_decisions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("session_policy_id", sa.String(36), nullable=False),
            sa.Column("thread_activity_id", sa.String(36), nullable=False),
            sa.Column("turn_identity_key", sa.String(128), nullable=False),
            sa.Column("content_fingerprint", sa.String(64), nullable=False),
            sa.Column(
                "state",
                _enum_type(connection, "codex_turn_decision_state"),
                nullable=False,
                server_default=sa.text("'pending'"),
            ),
            sa.Column("verdict", _enum_type(connection, "codex_turn_risk_verdict"), nullable=True),
            sa.Column("classifier_policy_version", sa.String(128), nullable=False),
            sa.Column("classifier_model", sa.String(255), nullable=False),
            sa.Column("classifier_account_id", sa.String(), nullable=True),
            sa.Column("reason_code", sa.String(64), nullable=True),
            sa.Column("claim_token_hash", sa.String(64), nullable=False),
            sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("fencing_generation", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(
                ["session_policy_id"],
                ["codex_session_policies.id"],
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["thread_activity_id", "session_policy_id"],
                ["codex_thread_activities.id", "codex_thread_activities.session_policy_id"],
                name="fk_codex_turn_decision_thread_session",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["classifier_account_id"],
                ["accounts.id"],
                ondelete="SET NULL",
            ),
            sa.UniqueConstraint(
                "session_policy_id",
                "turn_identity_key",
                name="uq_codex_turn_decision_session_turn",
            ),
        )

    indexes = (
        (
            "codex_session_policies",
            "idx_codex_session_policy_tenant_last_seen",
            ["tenant_scope", sa.text("last_seen_at DESC")],
        ),
        (
            "codex_session_policies",
            "idx_codex_session_policy_active_inventory",
            ["ended_at", sa.text("last_seen_at DESC"), sa.text("id DESC")],
        ),
        ("codex_session_policies", "idx_codex_session_policy_routing", ["routing_class"]),
        ("codex_session_aliases", "idx_codex_session_alias_session", ["session_policy_id"]),
        (
            "codex_thread_activities",
            "idx_codex_thread_activity_session_status",
            ["session_policy_id", "status"],
        ),
        (
            "codex_thread_activities",
            "idx_codex_thread_activity_last_seen",
            [sa.text("last_seen_at DESC")],
        ),
        (
            "codex_turn_risk_decisions",
            "idx_codex_turn_decision_session_started",
            ["session_policy_id", sa.text("started_at DESC")],
        ),
        (
            "codex_turn_risk_decisions",
            "idx_codex_turn_decision_session_latest",
            ["session_policy_id", sa.text("started_at DESC"), sa.text("id DESC")],
        ),
        (
            "codex_turn_risk_decisions",
            "idx_codex_turn_decision_state_lease",
            ["state", "lease_expires_at"],
        ),
        (
            "codex_turn_risk_decisions",
            "idx_codex_turn_decision_thread",
            ["thread_activity_id"],
        ),
    )
    for table_name, index_name, columns in indexes:
        _ensure_index(connection, table_name, index_name, columns)


def upgrade() -> None:
    bind = op.get_bind()
    _ensure_postgresql_enum_types(bind)
    _scope_sticky_sessions(bind)
    _create_codex_session_tables(bind)


def downgrade() -> None:
    """This persistence cutover is intentionally forward-only."""

    return
