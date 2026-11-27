"""Associate VPN orders with Platega transactions."""

from alembic import op
import sqlalchemy as sa

revision = "006_platega"
down_revision = "005_remnawave_orders"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("vpn_orders", sa.Column("provider_transaction_id", sa.Uuid()))
    op.add_column("vpn_orders", sa.Column("provider_payload", sa.Text()))
    op.add_column("vpn_orders", sa.Column("checkout_url", sa.Text()))
    op.drop_index("vpn_one_open_order", table_name="vpn_orders")
    op.create_index(
        "vpn_one_open_order", "vpn_orders", ["tg_id"], unique=True,
        postgresql_where=sa.text(
            "status='draft' OR (provider_transaction_id IS NULL AND status IN ('submitted','applying'))"
        ),
    )
    op.create_index(
        "vpn_orders_provider_transaction", "vpn_orders",
        ["provider_transaction_id"], unique=True,
    )


def downgrade():
    op.drop_index("vpn_one_open_order", table_name="vpn_orders")
    op.create_index(
        "vpn_one_open_order", "vpn_orders", ["tg_id"], unique=True,
        postgresql_where=sa.text("status IN ('draft','submitted','applying')"),
    )
    op.drop_index("vpn_orders_provider_transaction", table_name="vpn_orders")
    op.drop_column("vpn_orders", "checkout_url")
    op.drop_column("vpn_orders", "provider_payload")
    op.drop_column("vpn_orders", "provider_transaction_id")
