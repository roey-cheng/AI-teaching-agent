"""Bind exact course file versions to their courses. Existing files start unassigned."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "20261206_0010"
down_revision = "20261206_0009"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "coursework_materials",
        sa.Column("course_id", sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
                  sa.ForeignKey("coursework_courses.id"), primary_key=True, nullable=False),
        sa.Column("source", sa.String(255).with_variant(
            mysql.VARCHAR(255, collation="utf8mb4_bin"), "mysql"), primary_key=True, nullable=False),
        sa.Column("sha256", sa.String(64), primary_key=True, nullable=False),
        mysql_engine="InnoDB", mysql_charset="utf8mb4",
    )


def downgrade():
    op.drop_table("coursework_materials")
