"""离线验证业务表结构；不连接 MySQL，不执行 SQL，不以此替代迁移验收。"""

import unittest
from collections import Counter

from sqlalchemy import CheckConstraint, DefaultClause, String, Table, UniqueConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects.mysql import BIGINT, CHAR, DATETIME, LONGTEXT, TEXT, VARCHAR
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.base import Base
from app.models import (
    AgentMemory,
    AgentTurnRecord,
    AuthSession,
    ChatSession,
    GenerationAttempt,
    GenerationControl,
    MemoryConsolidationJob,
    MemoryConsolidationState,
    MemoryTopicRevision,
    MemoryWriteReceipt,
    Message,
    PublishedChatCheckpoint,
    User,
)
from app.models.agent_memory import MEMORY_TOPIC_TYPES
from app.models.coursework import (
    CourseworkAssignment,
    CourseworkAttempt,
    CourseworkChat,
    CourseworkCourse,
    CourseworkMaterial,
    CourseworkMember,
    CourseworkProblem,
    CourseworkRecipient,
)
from testing_support import require_type


def checks_for(model):
    """把 CHECK 文本的换行压成空格，方便验证；不会执行检查表达式。"""
    return {
        constraint.name: " ".join(str(constraint.sqltext).split())
        for constraint in require_type(model.__table__, Table).constraints
        if isinstance(constraint, CheckConstraint)
    }


class ChatModelsTest(unittest.TestCase):
    def test_consolidation_model_renames_keep_sql_schema(self):
        self.assertEqual(MemoryConsolidationState.__tablename__, "memory_consolidation_state")
        self.assertEqual(MemoryConsolidationJob.__tablename__, "memory_consolidation_jobs")
        self.assertEqual(
            list(require_type(MemoryConsolidationState.__table__, Table).columns.keys()),
            [
                "user_id",
                "cursor",
                "pending_ids",
                "dirty",
                "last_activity_at",
                "due_at",
                "failures",
                "paused",
            ],
        )
        self.assertEqual(
            list(require_type(MemoryConsolidationJob.__table__, Table).columns.keys()),
            [
                "job_id",
                "user_id",
                "quota_date",
                "status",
                "source_ids",
                "created_at",
                "finished_at",
                "error_code",
            ],
        )

    def test_all_models_share_metadata_and_map_successfully(self):
        configure_mappers()
        models = (
            CourseworkCourse,
            CourseworkMaterial,
            CourseworkMember,
            CourseworkAssignment,
            CourseworkRecipient,
            CourseworkProblem,
            CourseworkAttempt,
            CourseworkChat,
            User,
            AuthSession,
            ChatSession,
            Message,
            AgentMemory,
            GenerationControl,
            GenerationAttempt,
            AgentTurnRecord,
            MemoryConsolidationJob,
            MemoryConsolidationState,
            MemoryTopicRevision,
            PublishedChatCheckpoint,
            MemoryWriteReceipt,
        )
        self.assertEqual(set(Base.metadata.tables), {model.__tablename__ for model in models})
        for model in models:
            with self.subTest(model=model.__name__):
                self.assertIs(require_type(model.__table__, Table).metadata, Base.metadata)

    def test_columns_and_nullability_match_design(self):
        definitions = {
            AuthSession: (
                "auth_session_id user_id token_hash created_at expires_at revoked_at",
                {"revoked_at"},
            ),
            ChatSession: (
                "chat_session_id user_id title title_is_manual last_activity_at created_at updated_at",
                set(),
            ),
            Message: (
                (
                    "message_id chat_session_id role content in_reply_to_message_id client_message_key "
                    "model_key created_at updated_at attempt_id retry_of_attempt_id generation_status "
                    "generation_error_code generation_error_message image_bytes"
                ),
                {
                    "in_reply_to_message_id",
                    "client_message_key",
                    "model_key",
                    "attempt_id",
                    "retry_of_attempt_id",
                    "generation_status",
                    "generation_error_code",
                    "generation_error_message",
                    "image_bytes",
                },
            ),
            AgentMemory: (
                "memory_id user_id memory_key memory_type summary created_at updated_at",
                set(),
            ),
            GenerationControl: ("control_id", set()),
            GenerationAttempt: (
                "attempt_id user_id message_id quota_date status created_at finished_at",
                {"finished_at"},
            ),
        }
        for model, (names, nullable) in definitions.items():
            with self.subTest(model=model.__name__):
                columns = require_type(model.__table__, Table).columns
                self.assertEqual(list(columns.keys()), names.split())
                self.assertEqual({column.name for column in columns if column.nullable}, nullable)
                self.assertEqual(
                    list(require_type(model.__table__, Table).primary_key.columns.keys()),
                    [names.split()[0]],
                )

    def test_ids_and_foreign_keys_use_unsigned_bigint_and_restrict(self):
        expected = {
            "auth_sessions.user_id": "users.user_id",
            "chat_sessions.user_id": "users.user_id",
            "messages.chat_session_id": "chat_sessions.chat_session_id",
            "messages.in_reply_to_message_id": "messages.message_id",
            "agent_memory.user_id": "users.user_id",
            "generation_attempts.user_id": "users.user_id",
            "generation_attempts.message_id": "messages.message_id",
        }
        actual = {}
        expected.update(
            {
                "agent_turn_records.question_id": "messages.message_id",
                "agent_turn_records.user_id": "users.user_id",
                "memory_consolidation_state.user_id": "users.user_id",
                "memory_consolidation_jobs.user_id": "users.user_id",
                "memory_topic_revisions.user_id": "users.user_id",
                "chat_thread_heads.chat_session_id": "chat_sessions.chat_session_id",
                "chat_thread_heads.user_id": "users.user_id",
                "memory_write_receipts.question_id": "messages.message_id",
                "memory_write_receipts.user_id": "users.user_id",
                "coursework_materials.course_id": "coursework_courses.id",
                "coursework_members.course_id": "coursework_courses.id",
                "coursework_members.user_id": "users.user_id",
                "coursework_assignments.course_id": "coursework_courses.id",
                "coursework_assignments.teacher_id": "users.user_id",
                "coursework_problems.assignment_id": "coursework_assignments.id",
                "coursework_recipients.assignment_id": "coursework_assignments.id",
                "coursework_recipients.student_id": "users.user_id",
                "coursework_attempts.problem_id": "coursework_problems.id",
                "coursework_attempts.student_id": "users.user_id",
                "coursework_chats.problem_id": "coursework_problems.id",
                "coursework_chats.assignment_id": "coursework_assignments.id",
                "coursework_chats.student_id": "users.user_id",
                "coursework_chats.session_id": "chat_sessions.chat_session_id",
            }
        )
        for table in Base.metadata.tables.values():
            for column in table.columns:
                material_key_lengths = {"source": 255, "sha256": 64}
                if table.name == "coursework_materials" and column.name in material_key_lengths:
                    self.assertTrue(column.primary_key)
                    self.assertIsInstance(column.type, String)
                    self.assertEqual(column.type.length, material_key_lengths[column.name])
                elif column.foreign_keys or (
                    column.primary_key
                    and column.name not in {"control_id", "attempt_id", "job_id", "memory_key"}
                ):
                    sql_type = column.type.dialect_impl(mysql.dialect())
                    assert isinstance(sql_type, BIGINT)
                    self.assertTrue(sql_type.unsigned)
                if column.primary_key:
                    if table.name in {
                        "users",
                        "auth_sessions",
                        "chat_sessions",
                        "messages",
                        "agent_memory",
                    }:
                        self.assertTrue(column.autoincrement)
                    self.assertFalse(column.nullable)
                for foreign_key in column.foreign_keys:
                    actual[f"{table.name}.{column.name}"] = foreign_key.target_fullname
                    expected_action = None if table.name.startswith("coursework_") else "RESTRICT"
                    # InnoDB uses RESTRICT by default when no action is specified.
                    self.assertEqual(foreign_key.ondelete, expected_action)
                    self.assertEqual(foreign_key.onupdate, expected_action)
                    # 访问 .column 会实际解析目标，发现拼错表名/字段名时测试会失败。
                    self.assertIs(foreign_key.column.table.metadata, Base.metadata)
        self.assertEqual(actual, expected)
        self.assertFalse(require_type(Message.__table__, Table).c.retry_of_attempt_id.foreign_keys)

    def test_unique_constraints_match_design(self):
        expected = {
            "users": {("email",)},
            "auth_sessions": {("token_hash",)},
            "chat_sessions": set(),
            "messages": {
                ("chat_session_id", "client_message_key"),
                ("in_reply_to_message_id",),
                ("attempt_id",),
            },
            "agent_memory": {("user_id", "memory_key")},
            "generation_control": set(),
            "generation_attempts": set(),
        }
        for table_name, unique_columns in expected.items():
            with self.subTest(table=table_name):
                actual = {
                    tuple(constraint.columns.keys())
                    for constraint in Base.metadata.tables[table_name].constraints
                    if isinstance(constraint, UniqueConstraint)
                }
                self.assertEqual(actual, unique_columns)

    def test_non_unique_indexes_match_design(self):
        expected = {
            "users": set(),
            "auth_sessions": {("user_id", "expires_at")},
            "chat_sessions": {("user_id", "last_activity_at", "chat_session_id")},
            "messages": {
                ("chat_session_id", "created_at", "message_id"),
                ("generation_status", "message_id"),
            },
            "agent_memory": {("user_id", "updated_at", "memory_id")},
            "generation_control": set(),
            "generation_attempts": {
                ("quota_date", "user_id", "attempt_id"),
                ("status", "attempt_id"),
                ("message_id", "created_at"),
            },
        }
        for table_name, indexes in expected.items():
            table = Base.metadata.tables[table_name]
            with self.subTest(table=table_name):
                self.assertEqual({tuple(index.columns.keys()) for index in table.indexes}, indexes)
                self.assertTrue(all(not index.unique for index in table.indexes))

    def test_text_types_lengths_and_binary_comparisons(self):
        expected = {
            (AuthSession, "token_hash"): (CHAR, 64),
            (Message, "role"): (VARCHAR, 16),
            (Message, "client_message_key"): (VARCHAR, 64),
            (Message, "attempt_id"): (CHAR, 36),
            (Message, "retry_of_attempt_id"): (CHAR, 36),
            (Message, "generation_status"): (VARCHAR, 16),
            (Message, "generation_error_code"): (VARCHAR, 64),
            (AgentMemory, "memory_key"): (VARCHAR, 64),
            (AgentMemory, "memory_type"): (VARCHAR, 32),
        }
        for (model, name), (column_type, length) in expected.items():
            with self.subTest(model=model.__name__, column=name):
                actual = require_type(model.__table__, Table).c[name].type
                assert isinstance(actual, column_type)
                self.assertEqual(actual.length, length)
                self.assertEqual(actual.charset, "ascii")
                self.assertEqual(actual.collation, "ascii_bin")
        assert isinstance(require_type(Message.__table__, Table).c.content.type, LONGTEXT)
        assert isinstance(require_type(AgentMemory.__table__, Table).c.summary.type, TEXT)
        self.assertEqual(
            require_type(
                require_type(Message.__table__, Table).c.generation_error_message.type, String
            ).length,
            500,
        )
        self.assertEqual(
            require_type(require_type(Message.__table__, Table).c.model_key.type, String).length,
            128,
        )
        self.assertEqual(
            require_type(require_type(ChatSession.__table__, Table).c.title.type, String).length,
            100,
        )

    def test_auth_and_chat_checks_and_defaults(self):
        self.assertEqual(
            checks_for(AuthSession),
            {
                "ck_auth_sessions_expiry": "expires_at > created_at",
                "ck_auth_sessions_revocation": "revoked_at IS NULL OR revoked_at >= created_at",
            },
        )
        self.assertEqual(
            checks_for(ChatSession),
            {
                "ck_chat_sessions_title": "CHAR_LENGTH(title) BETWEEN 1 AND 100",
                "ck_chat_sessions_manual_title": "title_is_manual IN (0, 1)",
            },
        )
        self.assertEqual(
            require_type(
                require_type(ChatSession.__table__, Table).c.title.server_default, DefaultClause
            ).arg,
            "新对话",
        )
        self.assertEqual(
            str(
                require_type(
                    require_type(ChatSession.__table__, Table).c.title_is_manual.server_default,
                    DefaultClause,
                ).arg
            ),
            "0",
        )

    def test_message_checks_explicitly_guard_nulls_and_roles(self):
        checks = checks_for(Message)
        self.assertEqual(
            set(checks),
            {
                "ck_messages_role",
                "ck_messages_content_not_empty",
                "ck_messages_user_content_length",
                "ck_messages_role_fields",
            },
        )
        self.assertEqual(checks["ck_messages_role"], "role IN ('USER', 'ASSISTANT')")
        self.assertEqual(checks["ck_messages_content_not_empty"], "CHAR_LENGTH(content) > 0")
        self.assertEqual(
            checks["ck_messages_user_content_length"],
            "role <> 'USER' OR CHAR_LENGTH(content) <= 20000",
        )
        rule = checks["ck_messages_role_fields"]
        user_rule, assistant_rule = rule.split("OR (role = 'ASSISTANT'", 1)
        for name in (
            "client_message_key",
            "attempt_id",
            "generation_status",
            "generation_error_code",
            "generation_error_message",
        ):
            self.assertIn(f"{name} IS NOT NULL", user_rule)
            self.assertIn(f"{name} IS NULL", assistant_rule)
        for fragment in (
            "role = 'USER'",
            "in_reply_to_message_id IS NULL",
            "model_key IS NULL",
            "generation_status IN ('RUNNING', 'SUCCEEDED', 'FAILED')",
            "retry_of_attempt_id IS NULL OR retry_of_attempt_id <> attempt_id",
            "generation_status = 'FAILED'",
            "CHAR_LENGTH(generation_error_code) > 0",
            "CHAR_LENGTH(generation_error_message) > 0",
            (
                "generation_status IN ('RUNNING', 'SUCCEEDED') AND generation_error_code IS NULL "
                "AND generation_error_message IS NULL"
            ),
        ):
            self.assertIn(fragment, user_rule)
        self.assertIn("retry_of_attempt_id IS NULL", assistant_rule)
        self.assertIn("in_reply_to_message_id IS NOT NULL", assistant_rule)

    def test_memory_has_exactly_12_teaching_topic_pairs(self):
        groups = {
            "LEARNING_PREFERENCE": (
                "preference.language preference.explanation_style preference.detail_level "
                "preference.example_style preference.code_style preference.hint_style "
                "preference.pacing preference.knowledge_connections"
            ),
            "LEARNING_GOAL": "learning.goal",
            "PROGRAMMING_BACKGROUND": (
                "programming.level programming.languages programming.known_concepts"
            ),
        }
        expected = {key: category for category, keys in groups.items() for key in keys.split()}
        self.assertEqual(dict(MEMORY_TOPIC_TYPES), expected)
        self.assertEqual(len(MEMORY_TOPIC_TYPES), 12)
        self.assertEqual(
            Counter(MEMORY_TOPIC_TYPES.values()),
            {
                "LEARNING_PREFERENCE": 8,
                "LEARNING_GOAL": 1,
                "PROGRAMMING_BACKGROUND": 3,
            },
        )
        checks = checks_for(AgentMemory)
        self.assertEqual(
            checks["ck_agent_memory_summary"], "CHAR_LENGTH(summary) BETWEEN 1 AND 500"
        )
        # 每个 OR 分支必须同时匹配 key 和 type，不能让合法 key 搭配错误分类。
        self.assertEqual(
            set(checks["ck_agent_memory_topic_type"].split(" OR ")),
            {
                f"(memory_key = '{key}' AND memory_type = '{category}')"
                for key, category in expected.items()
            },
        )

    def test_time_columns_are_explicit_utc_values_not_automatic_updates(self):
        for table in Base.metadata.tables.values():
            for column in table.columns:
                if column.name.endswith("_at"):
                    with self.subTest(table=table.name, column=column.name):
                        sql_type = column.type.dialect_impl(mysql.dialect())
                        assert isinstance(sql_type, DATETIME)
                        self.assertEqual(sql_type.fsp, 6)
                        self.assertIsNone(column.default)
                        self.assertIsNone(column.server_default)
                        self.assertIsNone(column.onupdate)
                        self.assertIsNone(column.server_onupdate)

    def test_all_mysql_tables_and_indexes_compile_without_execution(self):
        # sorted_tables 同时核验跨表依赖可解析，不会执行 CREATE TABLE。
        tables = Base.metadata.sorted_tables
        order = [table.name for table in tables]
        self.assertLess(order.index("users"), order.index("chat_sessions"))
        self.assertLess(order.index("chat_sessions"), order.index("messages"))
        for table in tables:
            with self.subTest(table=table.name):
                ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
                self.assertIn(f"CREATE TABLE {table.name}", ddl)
                self.assertIn("ENGINE=InnoDB", ddl)
                self.assertIn("CHARSET=utf8mb4", ddl)
                for constraint in table.constraints:
                    if constraint.name:
                        self.assertIn(f"CONSTRAINT {constraint.name}", ddl)
                for index in table.indexes:
                    sql = str(CreateIndex(index).compile(dialect=mysql.dialect()))
                    self.assertIn(f"CREATE INDEX {index.name}", sql)


if __name__ == "__main__":
    unittest.main()
