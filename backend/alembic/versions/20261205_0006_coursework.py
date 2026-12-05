"""Add course memberships, private grading data, attempt history and chat links."""

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision = "20261205_0006"
down_revision = "20261025_0005"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "coursework_courses",
        sa.Column(
            "id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("title", sa.String(160), nullable=False),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "coursework_members",
        sa.Column(
            "course_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("coursework_courses.id"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("users.user_id"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("role", sa.String(8), nullable=False),
        sa.Column("group", sa.String(80), nullable=True),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "coursework_assignments",
        sa.Column(
            "id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "course_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("coursework_courses.id"),
            nullable=False,
        ),
        sa.Column(
            "teacher_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("users.user_id"),
            nullable=False,
        ),
        sa.Column("title", sa.String(160), nullable=False),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "coursework_problems",
        sa.Column(
            "id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "assignment_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("coursework_assignments.id"),
            nullable=False,
        ),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("starter_code", sa.Text(), nullable=False),
        sa.Column("reference_code", sa.Text(), nullable=False),
        sa.Column("public_tests", sa.JSON(), nullable=False),
        sa.Column("hidden_tests", sa.JSON(), nullable=False),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "coursework_recipients",
        sa.Column(
            "assignment_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("coursework_assignments.id"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "student_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("users.user_id"),
            primary_key=True,
            nullable=False,
        ),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "coursework_attempts",
        sa.Column(
            "id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "problem_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("coursework_problems.id"),
            nullable=False,
        ),
        sa.Column(
            "student_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("users.user_id"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("passed", sa.Integer(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("public_results", sa.JSON(), nullable=False),
        sa.Column("hidden_results", sa.JSON(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql"), nullable=False
        ),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "coursework_chats",
        sa.Column(
            "student_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("users.user_id"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "assignment_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("coursework_assignments.id"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "problem_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("coursework_problems.id"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "session_id",
            sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
            sa.ForeignKey("chat_sessions.chat_session_id"),
            unique=True,
            nullable=False,
        ),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("visible_result", sa.JSON(), nullable=True),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )


def downgrade():
    raise RuntimeError("Coursework history requires an explicit backup/rollback plan")
