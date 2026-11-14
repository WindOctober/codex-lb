"""add starred non-KYC preference override

Revision ID: 20260808_000000_add_starred_non_kyc_override
Revises: 20260722_000000_add_codex_risk_routing_mode
Create Date: 2026-08-08 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision = "20260808_000000_add_starred_non_kyc_override"
down_revision = "20260722_000000_add_codex_risk_routing_mode"
branch_labels = None
depends_on = None


def _columns(connection: Connection, table_name: str) -> set[str]:
    inspector = sa.inspect(connection)
    if not inspector.has_table(table_name):
        return set()
    return {str(column["name"]) for column in inspector.get_columns(table_name) if column.get("name") is not None}


def upgrade() -> None:
    bind = op.get_bind()
    existing_columns = _columns(bind, "dashboard_settings")
    if not existing_columns or "starred_account_override_enabled" in existing_columns:
        return
    with op.batch_alter_table("dashboard_settings") as batch_op:
        batch_op.add_column(
            sa.Column(
                "starred_account_override_enabled",
                sa.Boolean(),
                server_default=sa.false(),
                nullable=False,
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    existing_columns = _columns(bind, "dashboard_settings")
    if "starred_account_override_enabled" not in existing_columns:
        return
    with op.batch_alter_table("dashboard_settings") as batch_op:
        batch_op.drop_column("starred_account_override_enabled")
