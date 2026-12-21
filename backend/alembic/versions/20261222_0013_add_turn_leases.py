"""Fence root workers with expiring leases."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_0013"
down_revision = "20261222_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runtime_turns", sa.Column("lease_owner", sa.Uuid()))
    op.add_column("runtime_turns", sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
    op.add_column("runtime_turns", sa.Column("lease_generation", sa.BigInteger(), nullable=False, server_default="0"))
    op.create_check_constraint(
        "ck_turn_lease", "runtime_turns",
        "lease_generation >= 0 AND ((lease_owner IS NULL AND lease_expires_at IS NULL) OR "
        "(lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_generation > 0))",
    )
    op.create_index("ix_turn_lease", "runtime_turns", ["user_id", "lease_expires_at"],
                    postgresql_where=sa.text("lease_expires_at IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("ix_turn_lease", table_name="runtime_turns")
    op.drop_constraint("ck_turn_lease", "runtime_turns", type_="check")
    op.drop_column("runtime_turns", "lease_generation")
    op.drop_column("runtime_turns", "lease_expires_at")
    op.drop_column("runtime_turns", "lease_owner")