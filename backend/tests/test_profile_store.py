"""Native StoreBackend + SQLAlchemy Store boundary, without external services."""

import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from deepagents.backends import CompositeBackend, StateBackend, StoreBackend
from langgraph.store.base import GetOp, PutOp
from sqlalchemy.dialects import mysql

from app.agent.profile_store import (
    PROFILE_FACTS_PATH,
    PROFILE_MEMORY_PATH,
    ProfileStore,
    render_profile_facts,
    topic_path,
)
from app.agent.run_context import ChatRunDependencies, ProfileSnapshotStoreRouter
from app.models import AgentMemory
from testing_support import require_value


class ProfileStoreTest(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.row = AgentMemory(
            memory_id=7,
            user_id=1,
            memory_key="preference.language",
            memory_type="LEARNING_PREFERENCE",
            summary="中文",
            created_at=datetime(2026, 10, 1),
            updated_at=datetime(2026, 10, 2),
        )
        self.session.scalars.return_value.all.return_value = [self.row]
        self.store = ProfileStore(1, self.session)
        self.path = topic_path("preference.language")

    def test_native_backend_reads_existing_rows_and_derived_profile(self):
        backend = self.store.backend()
        self.assertIs(type(backend), StoreBackend)
        self.assertEqual(backend.download_files([self.path])[0].content, "中文".encode())
        content = backend.download_files([PROFILE_MEMORY_PATH])[0].content
        assert content is not None
        self.assertIn("中文", content.decode())
        item = self.store.get(self.store.namespace, self.path)
        assert item is not None
        self.assertEqual(item.created_at, self.row.created_at)
        self.assertEqual(item.updated_at, self.row.updated_at)

    def test_facts_use_one_bounded_read_and_scope_search(self):
        self.assertEqual(self.store.facts(), {"preference.language": "中文"})
        self.session.scalars.assert_called_once()
        self.assertIsNone(self.store.get(("users", "2", "profile"), self.path))
        self.assertEqual(self.store.search(("users", "2")), [])
        self.assertEqual(self.store.list_namespaces(), [self.store.namespace])
        self.assertEqual(len(self.store.search(self.store.namespace, limit=1, offset=1)), 1)
        self.assertEqual(self.store.search(self.store.namespace, filter={"content": "absent"}), [])

    def test_new_store_reloads_changes_instead_of_caching_rows(self):
        self.assertEqual(self.store.facts()["preference.language"], "中文")
        self.row.summary = "English"
        fresh = ProfileStore(1, self.session)
        self.assertEqual(fresh.facts()["preference.language"], "English")

    def test_read_only_denies_direct_store_and_native_file_writes(self):
        for call in (
            lambda: self.store.put(self.store.namespace, self.path, {"content": "new"}),
            lambda: self.store.backend().write(self.path, "new"),
            lambda: self.store.backend().delete(self.path),
        ):
            with self.assertRaises(PermissionError):
                call()
        self.session.execute.assert_not_called()

    def test_native_write_uses_existing_table_and_never_commits(self):
        store = ProfileStore(1, self.session, writable=True)
        result = store.backend().upload_files([(self.path, b"English")])
        self.assertIsNone(result[0].error)
        compiled = self.session.execute.call_args.args[0].compile(dialect=mysql.dialect())
        self.assertEqual(compiled.params["user_id_m0"], 1)
        self.assertEqual(compiled.params["summary_m0"], "English")
        self.assertIn("ON DUPLICATE KEY UPDATE", str(compiled))
        self.assertNotIn("memory_id", str(compiled).split("ON DUPLICATE KEY UPDATE")[1])
        self.session.commit.assert_not_called()
        self.session.rollback.assert_not_called()

    def test_bad_trailing_operation_validated_before_any_sql_write(self):
        store = ProfileStore(1, self.session, writable=True)
        valid = PutOp(store.namespace, self.path, {"content": "valid"})
        for invalid in (
            PutOp(("users", "2", "profile"), self.path, {"content": "other user"}),
            PutOp(store.namespace, PROFILE_MEMORY_PATH, {"content": "index overwrite"}),
            PutOp(store.namespace, "/etc/passwd", {"content": "host file"}),
            PutOp(store.namespace, self.path, None),
            PutOp(store.namespace, self.path, {"content": "x" * 501}),
            PutOp(store.namespace, self.path, {"content": "   "}),
            PutOp(store.namespace, self.path, {"content": "YQ==", "encoding": "base64"}),
            PutOp(store.namespace, self.path, {"content": "valid"}, ttl=1),
        ):
            with self.subTest(op=invalid.key), self.assertRaises((ValueError, PermissionError)):
                store.batch([valid, invalid])
        self.session.execute.assert_not_called()

    def test_invalid_persisted_owner_rejected(self):
        self.row.user_id = 2
        with self.assertRaises(ValueError):
            self.store.facts()

    def test_turn_snapshot_never_follows_later_mutations(self):
        facts = {"preference.language": "中文"}
        store = ProfileStore.read_only_snapshot(1, "index", facts=facts)
        facts["preference.language"] = "English"
        self.assertEqual(store.backend().download_files([self.path])[0].content, "中文".encode())
        item = store.get(store.namespace, self.path)
        assert item is not None
        item.value["content"] = "forged"
        self.assertEqual(store.backend().download_files([self.path])[0].content, "中文".encode())


class AsyncProfileStoreTest(unittest.IsolatedAsyncioTestCase):
    async def test_session_cannot_leak_into_graph_threads(self):
        session = MagicMock()
        store = ProfileStore(1, session)
        with self.assertRaises(RuntimeError):
            await store.aget(store.namespace, PROFILE_MEMORY_PATH)
        session.scalars.assert_not_called()


class ProfileFileRouteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = ProfileStore.read_only_snapshot(7, "index", strip_memory_mount_prefix=True)
        self.namespace = self.store.namespace
        self.router = ProfileSnapshotStoreRouter()
        self.attempt = MagicMock(
            profile_writer=SimpleNamespace(can_edit=True),
            profile_file_read=True,
            profile_facts={"preference.language": "中文"},
            persist_profile_file=AsyncMock(),
        )
        self.context = ChatRunDependencies(MagicMock(), self.store, self.attempt)
        self.runtime = patch(
            "app.agent.run_context.require_chat_run_dependencies", return_value=self.context
        )
        self.mock_runtime = self.runtime.start()
        self.addCleanup(self.runtime.stop)
        self.backend = CompositeBackend(
            default=StateBackend(),
            routes={
                "/memories/": StoreBackend(store=self.router, namespace=lambda _: self.namespace)
            },
        )

    async def test_native_edit_uses_the_canonical_commit_for_all_subsequent_reads(self):
        proposed = (
            '[{"memory_key":"preference.language","summary":"中文","source_quote":"quote-marker"}]'
        )
        self.assertEqual(
            (await self.backend.adownload_files([PROFILE_FACTS_PATH]))[0].content, b"[]"
        )
        result = await self.backend.aedit(PROFILE_FACTS_PATH, "[]", proposed)
        self.assertIsNone(result.error)
        self.assertEqual(result.path, PROFILE_FACTS_PATH)
        self.assertEqual(result.occurrences, 1)
        self.attempt.persist_profile_file.assert_awaited_once_with(proposed)
        files = await self.backend.adownload_files(
            [PROFILE_FACTS_PATH, PROFILE_MEMORY_PATH, topic_path("preference.language")]
        )
        data, index, topic = [require_value(f.content).decode() for f in files]
        self.assertEqual(
            json.loads(data), [{"memory_key": "preference.language", "summary": "中文"}]
        )
        self.assertIn("中文", index)
        self.assertEqual(topic, "中文")
        self.assertNotIn("quote-marker", data + index + topic)
        self.assertIsNotNone((await self.backend.aedit(PROFILE_FACTS_PATH, "absent", "")).error)
        self.attempt.persist_profile_file.assert_awaited_once()

    def test_virtual_document_has_one_sorted_json_object_per_line(self):
        facts = {"preference.language": "中文\n英文", "learning.goal": 'JSON "strings"'}
        document = render_profile_facts(facts)
        rows = json.loads(document)
        self.assertEqual([row["memory_key"] for row in rows], sorted(facts))
        self.assertEqual([row["summary"] for row in rows], [facts[k] for k in sorted(facts)])
        self.assertEqual(len(document.splitlines()), 4)

    async def test_failed_write_preserves_the_prior_view(self):
        self.attempt.persist_profile_file.side_effect = ValueError("conflict")
        with self.assertRaisesRegex(ValueError, "conflict"):
            await self.backend.aedit(PROFILE_FACTS_PATH, "[]", "proposed")
        self.assertEqual(
            (await self.backend.adownload_files([PROFILE_FACTS_PATH]))[0].content, b"[]"
        )

    async def test_only_one_scoped_utf8_async_put_after_a_complete_permitted_read_is_accepted(self):
        value = {"content": "[]", "encoding": "utf-8"}
        op = PutOp(self.namespace, "/facts.json", value)
        for ops in [
            [op, op],
            [GetOp(self.namespace, op.key), op],
            [op._replace(namespace=("users", "8", "profile"))],
            [op._replace(key=PROFILE_FACTS_PATH)],
            [op._replace(key="/profile.md")],
            [op._replace(value=None)],
            [op._replace(ttl=1)],
            [op._replace(index=False)],
            [op._replace(value={**value, "encoding": "base64"})],
            [op._replace(value={**value, "unknown": True})],
            [op._replace(value={**value, "modified_at": []})],
            [op._replace(value={**value, "content": []})],
        ]:
            with self.subTest(ops=ops), self.assertRaises((PermissionError, ValueError)):
                await self.router.abatch(ops)
        with self.assertRaises(PermissionError):
            self.router.batch([op])
        with self.assertRaises(PermissionError):
            await self.store.abatch([op])
        self.attempt.profile_file_read = False
        with self.assertRaises(PermissionError):
            await self.router.abatch([op])
        self.attempt.profile_file_read = True
        self.attempt.profile_writer.can_edit = False
        with self.assertRaises(PermissionError):
            await self.router.abatch([op])
        self.mock_runtime.return_value = ChatRunDependencies(MagicMock(), self.store)
        with self.assertRaises(PermissionError):
            await self.router.abatch([op])
        self.attempt.persist_profile_file.assert_not_awaited()
