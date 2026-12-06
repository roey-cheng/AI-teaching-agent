"""Store an optional screenshot on its owning chat message."""
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMBLOB
from alembic import op

revision = "20261206_0009"
down_revision = "20261205_0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("messages", sa.Column("image_bytes", MEDIUMBLOB(), nullable=True))


def downgrade():
    op.drop_column("messages", "image_bytes")
