"""Add Java answer forms and private support source to published problems."""

import sqlalchemy as sa
from alembic import op

revision = "20261205_0008"
down_revision = "20261205_0007"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("coursework_problems", sa.Column("answer_kind", sa.String(8), nullable=False, server_default="program"))
    op.add_column("coursework_problems", sa.Column("support_code", sa.Text(), nullable=True))


def downgrade():
    raise RuntimeError("Removing Java answer forms would invalidate published fragment assignments.")
