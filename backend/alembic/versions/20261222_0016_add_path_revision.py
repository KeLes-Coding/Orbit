"""Version conversation path selections."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_0016"
down_revision = "20261222_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("path_revision", sa.BigInteger(), nullable=False, server_default="1"))


def downgrade() -> None:
    op.drop_column("conversations", "path_revision")