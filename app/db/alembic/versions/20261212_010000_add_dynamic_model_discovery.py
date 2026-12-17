"""Persist discovered upstream models and per-account model catalog snapshots."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261212_010000_add_dynamic_model_discovery"
down_revision = "20261212_000000_add_accounts_codex_installation_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("discovered_models"):
        op.create_table(
            "discovered_models",
            sa.Column("slug", sa.String(), primary_key=True),
            sa.Column("display_name", sa.String(), nullable=False),
            sa.Column("visibility", sa.String(), nullable=False, server_default=sa.text("'list'")),
            sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("service_tiers_json", sa.Text(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("minimal_client_version", sa.String(), nullable=True),
            sa.Column("context_window", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("first_seen_at", sa.DateTime(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(), nullable=False),
            sa.Column("is_initial_seed", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("last_client_version", sa.String(), nullable=True),
        )
    indexes = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("discovered_models")}
    if "ix_discovered_models_first_seen_at" not in indexes:
        op.create_index("ix_discovered_models_first_seen_at", "discovered_models", ["first_seen_at"])

    if not sa.inspect(op.get_bind()).has_table("account_model_snapshots"):
        op.create_table(
            "account_model_snapshots",
            sa.Column(
                "account_id",
                sa.String(),
                sa.ForeignKey("accounts.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("models_json", sa.Text(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("client_version", sa.String(), nullable=True),
            sa.Column("refreshed_at", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("account_model_snapshots"):
        op.drop_table("account_model_snapshots")
    if inspector.has_table("discovered_models"):
        op.drop_table("discovered_models")
