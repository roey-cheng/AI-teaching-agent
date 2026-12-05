"""Course membership, immutable published assignments, submissions and chat links."""

from datetime import datetime
from typing import ClassVar

import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CourseworkCourse(Base):
    __tablename__ = "coursework_courses"
    __table_args__: ClassVar[dict] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        primary_key=True,
        nullable=False,
    )
    title: Mapped[str] = mapped_column(sa.String(160), nullable=False)


class CourseworkMember(Base):
    __tablename__ = "coursework_members"
    __table_args__: ClassVar[dict] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    course_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("coursework_courses.id"),
        primary_key=True,
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("users.user_id"),
        primary_key=True,
        nullable=False,
    )
    role: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    group: Mapped[str | None] = mapped_column(sa.String(80), nullable=True)


class CourseworkMaterial(Base):
    __tablename__ = "coursework_materials"
    __table_args__: ClassVar[dict] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    course_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("coursework_courses.id"), primary_key=True, nullable=False,
    )
    source: Mapped[str] = mapped_column(
        sa.String(255).with_variant(mysql.VARCHAR(255, collation="utf8mb4_bin"), "mysql"),
        primary_key=True, nullable=False,
    )
    sha256: Mapped[str] = mapped_column(sa.String(64), primary_key=True, nullable=False)


class CourseworkAssignment(Base):
    __tablename__ = "coursework_assignments"
    __table_args__: ClassVar[dict] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        primary_key=True,
        nullable=False,
    )
    course_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("coursework_courses.id"),
        nullable=False,
    )
    teacher_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("users.user_id"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(sa.String(160), nullable=False)


class CourseworkProblem(Base):
    __tablename__ = "coursework_problems"
    __table_args__: ClassVar[dict] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        primary_key=True,
        nullable=False,
    )
    assignment_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("coursework_assignments.id"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    prompt: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    starter_code: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    reference_code: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    public_tests: Mapped[list] = mapped_column(sa.JSON(), nullable=False)
    hidden_tests: Mapped[list] = mapped_column(sa.JSON(), nullable=False)
    language: Mapped[str] = mapped_column(sa.String(8), nullable=False, server_default="python")
    answer_kind: Mapped[str] = mapped_column(sa.String(8), nullable=False, server_default="program")
    support_code: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)


class CourseworkRecipient(Base):
    __tablename__ = "coursework_recipients"
    __table_args__: ClassVar[dict] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    assignment_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("coursework_assignments.id"),
        primary_key=True,
        nullable=False,
    )
    student_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("users.user_id"),
        primary_key=True,
        nullable=False,
    )


class CourseworkAttempt(Base):
    __tablename__ = "coursework_attempts"
    __table_args__: ClassVar[dict] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        primary_key=True,
        nullable=False,
    )
    problem_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("coursework_problems.id"),
        nullable=False,
    )
    student_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("users.user_id"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    code: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(12), nullable=False)
    passed: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    total: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    public_results: Mapped[list] = mapped_column(sa.JSON(), nullable=False)
    hidden_results: Mapped[list] = mapped_column(sa.JSON(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql"), nullable=False
    )


class CourseworkChat(Base):
    __tablename__ = "coursework_chats"
    __table_args__: ClassVar[dict] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    student_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("users.user_id"),
        primary_key=True,
        nullable=False,
    )
    assignment_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("coursework_assignments.id"),
        primary_key=True,
        nullable=False,
    )
    problem_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("coursework_problems.id"),
        primary_key=True,
        nullable=False,
    )
    session_id: Mapped[int] = mapped_column(
        sa.Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        sa.ForeignKey("chat_sessions.chat_session_id"),
        unique=True,
        nullable=False,
    )
    code: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    visible_result: Mapped[dict | None] = mapped_column(sa.JSON(), nullable=True)
