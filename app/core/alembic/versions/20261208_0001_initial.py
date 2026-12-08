"""Add issue primitives for exchanges, snapshots, sessions, and audit events."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261208_0001"
down_revision = None


def upgrade() -> None:
    op.add_column("manual_trades", sa.Column("exchange", sa.Text(), nullable=False, server_default="XNYS"))
    op.add_column("portfolio_snapshots", sa.Column("snapshot_period", sa.Text(), nullable=True))
    op.add_column("user_sessions", sa.Column("ip_address", sa.Text(), nullable=True))
    op.add_column("user_sessions", sa.Column("user_agent", sa.Text(), nullable=True))
    op.add_column("user_sessions", sa.Column("device_label", sa.Text(), nullable=True))
    op.create_table(
        "trading_audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("proposal_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("trade_proposals.id"), nullable=True),
        sa.Column("trade_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("executed_trades.id"), nullable=True),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("event_metadata", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_trading_audit_events_user_created", "trading_audit_events", ["user_id", "created_at"])
    op.create_unique_constraint(
        "portfolio_snapshot_period_unique",
        "portfolio_snapshots",
        ["user_id", "account_type", "snapshot_period"],
    )


def downgrade() -> None:
    op.drop_constraint("portfolio_snapshot_period_unique", "portfolio_snapshots", type="unique")
    op.drop_index("ix_trading_audit_events_user_created", table_name="trading_audit_events")
    op.drop_table("trading_audit_events")
    op.drop_column("user_sessions", "device_label")
    op.drop_column("user_sessions", "user_agent")
    op.drop_column("user_sessions", "ip_address")
    op.drop_column("portfolio_snapshots", "snapshot_period")
    op.drop_column("manual_trades", "exchange")
