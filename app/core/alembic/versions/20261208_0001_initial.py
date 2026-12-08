"""Add issue primitives for exchanges, snapshots, sessions, and audit events."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy import inspect
from libdb.models import Base

revision = "20261208_0001"
down_revision = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind)
    inspector = inspect(bind)

    def has_column(table: str, column: str) -> bool:
        return any(item["name"] == column for item in inspector.get_columns(table))

    if inspector.has_table("manual_trades") and not has_column("manual_trades", "exchange"):
        op.add_column("manual_trades", sa.Column("exchange", sa.Text(), nullable=False, server_default="XNYS"))
    if inspector.has_table("portfolio_snapshots") and not has_column("portfolio_snapshots", "snapshot_period"):
        op.add_column("portfolio_snapshots", sa.Column("snapshot_period", sa.Text(), nullable=True))
    if inspector.has_table("user_sessions"):
        for column in ("ip_address", "user_agent", "device_label"):
            if not has_column("user_sessions", column):
                op.add_column("user_sessions", sa.Column(column, sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_constraint("portfolio_snapshot_period_unique", "portfolio_snapshots", type="unique")
    op.drop_index("ix_trading_audit_events_user_created", table_name="trading_audit_events")
    op.drop_table("trading_audit_events")
    op.drop_column("user_sessions", "device_label")
    op.drop_column("user_sessions", "user_agent")
    op.drop_column("user_sessions", "ip_address")
    op.drop_column("portfolio_snapshots", "snapshot_period")
    op.drop_column("manual_trades", "exchange")
