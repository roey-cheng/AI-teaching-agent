"""Keep existing submissions associated with their original Python problems."""

import sqlalchemy as sa
from alembic import op

revision = "20261205_0007"
down_revision = "20261205_0006"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("coursework_problems", sa.Column("language", sa.String(8), nullable=False, server_default="python"))


def downgrade():
    raise RuntimeError("Removing the language field would change the meaning of published problems.")
