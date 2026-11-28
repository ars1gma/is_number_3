"""Создать таблицы броней и настроек имитаторов."""

from alembic import op

revision = "sim_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE simulators.reservations (
            id              BIGSERIAL   PRIMARY KEY,
            supplier        TEXT        NOT NULL
                CHECK (supplier IN ('AIRLINE','HOTEL','INSURANCE','TRANSFER')),
            idempotency_key TEXT        NOT NULL,
            request_hash    TEXT        NOT NULL,
            reservation_id  TEXT,
            status          TEXT        NOT NULL
                CHECK (status IN ('RESERVED','CONFIRMED','CANCELLED','REJECTED')),
            payload         JSONB       NOT NULL DEFAULT '{}'::jsonb,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (supplier, idempotency_key)
        )
    """)
    op.execute("""
        CREATE TABLE simulators.behavior (
            supplier    TEXT        NOT NULL
                CHECK (supplier IN ('AIRLINE','HOTEL','INSURANCE','TRANSFER')),
            operation   TEXT        NOT NULL
                CHECK (operation IN ('reserve','confirm','cancel','getStatus','*')),
            mode        TEXT        NOT NULL
                CHECK (mode IN ('OK','REJECT','DELAY','TIMEOUT_AFTER_SUCCESS','ERROR',
                                'DUPLICATE','CRASH')),
            delay_ms    INTEGER     NOT NULL DEFAULT 0,
            times_left  INTEGER,
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (supplier, operation)
        )
    """)


def downgrade() -> None:
    op.drop_table("behavior", schema="simulators")
    op.drop_table("reservations", schema="simulators")
