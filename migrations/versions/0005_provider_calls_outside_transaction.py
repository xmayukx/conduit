"""mark payments with a provider call running, and remember what created them

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("in_flight", sa.String(length=64), nullable=True))
    op.add_column("payments", sa.Column("in_flight_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payments", sa.Column("create_key", sa.String(length=255), nullable=True))
    op.add_column("payments", sa.Column("create_hash", sa.String(length=64), nullable=True))
    op.create_unique_constraint("uq_payments_create_key", "payments", ["create_key"])


def downgrade() -> None:
    op.drop_constraint("uq_payments_create_key", "payments", type_="unique")
    for column in ("create_hash", "create_key", "in_flight_at", "in_flight"):
        op.drop_column("payments", column)
