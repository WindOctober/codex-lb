"""Persist account quality observations and fenced probe claims."""

import sqlalchemy as sa
from alembic import op

revision = "20261114_000000_add_account_quality_monitor"
down_revision = "20260808_000000_add_starred_non_kyc_override"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("account_quality_monitors"):
        op.create_table(
            "account_quality_monitors",
            sa.Column("account_id", sa.String(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("state_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("next_check_at", sa.DateTime(), nullable=False),
            sa.Column("claim_token", sa.String(), nullable=True),
            sa.Column("lease_until", sa.DateTime(), nullable=True),
        )
    indexes = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("account_quality_monitors")}
    if "ix_account_quality_monitors_next_check_at" not in indexes:
        op.create_index("ix_account_quality_monitors_next_check_at", "account_quality_monitors", ["next_check_at"])


def downgrade() -> None:
    op.drop_table("account_quality_monitors")
