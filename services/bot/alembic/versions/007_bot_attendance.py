"""Daily Telegram bot attendance and email delivery status."""

from alembic import op

revision = "007_bot_attendance"
down_revision = "006_platega"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE bot_daily_visitors (
            visit_date DATE NOT NULL,
            tg_id BIGINT NOT NULL,
            username TEXT,
            first_seen TIMESTAMPTZ NOT NULL,
            last_seen TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (visit_date, tg_id)
        )
    """)
    op.create_index("ix_bot_daily_visitors_tg_id", "bot_daily_visitors", ["tg_id", "visit_date"])
    op.execute("""
        CREATE TABLE bot_attendance_reports (
            report_date DATE PRIMARY KEY,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)


def downgrade():
    op.drop_table("bot_attendance_reports")
    op.drop_table("bot_daily_visitors")
