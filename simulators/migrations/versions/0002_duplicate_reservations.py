"""Хранить брони, созданные режимом DUPLICATE, отдельно от обычных."""

from alembic import op

revision = "sim_0002"
down_revision = "sim_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE simulators.duplicate_reservations (
            LIKE simulators.reservations INCLUDING DEFAULTS INCLUDING CONSTRAINTS,
            PRIMARY KEY (id)
        )
    """)


def downgrade() -> None:
    op.drop_table("duplicate_reservations", schema="simulators")
