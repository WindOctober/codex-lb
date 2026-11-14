"""add API-key and session Codex risk-routing mode

Revision ID: 20260722_000000_add_codex_risk_routing_mode
Revises: 20260719_000000_add_codex_session_persistence
Create Date: 2026-07-22 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection

revision = "20260722_000000_add_codex_risk_routing_mode"
down_revision = "20260719_000000_add_codex_session_persistence"
branch_labels = None
depends_on = None

_ENUM_NAME = "codex_risk_routing_mode"
_ENUM_VALUES = ("classify_once", "reactive_non_kyc")


def _columns(connection: Connection, table_name: str) -> set[str]:
    inspector = sa.inspect(connection)
    if not inspector.has_table(table_name):
        return set()
    return {str(column["name"]) for column in inspector.get_columns(table_name) if column.get("name") is not None}


def _mode_type(connection: Connection) -> sa.Enum:
    if connection.dialect.name == "postgresql":
        return postgresql.ENUM(*_ENUM_VALUES, name=_ENUM_NAME, create_type=False)
    return sa.Enum(*_ENUM_VALUES, name=_ENUM_NAME)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        postgresql.ENUM(*_ENUM_VALUES, name=_ENUM_NAME).create(bind, checkfirst=True)

    for table_name in ("api_keys", "codex_session_policies"):
        columns = _columns(bind, table_name)
        if not columns or "codex_risk_routing_mode" in columns:
            continue
        with op.batch_alter_table(table_name) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "codex_risk_routing_mode",
                    _mode_type(bind),
                    nullable=False,
                    server_default=sa.text("'classify_once'"),
                )
            )


def downgrade() -> None:
    bind = op.get_bind()
    for table_name in ("codex_session_policies", "api_keys"):
        if "codex_risk_routing_mode" not in _columns(bind, table_name):
            continue
        with op.batch_alter_table(table_name) as batch_op:
            batch_op.drop_column("codex_risk_routing_mode")

    if bind.dialect.name == "postgresql":
        postgresql.ENUM(*_ENUM_VALUES, name=_ENUM_NAME).drop(bind, checkfirst=True)
