import asyncio
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.course_sources import router
from app.api.dependencies import require_current_user
from app.db import course_admin
from app.models.coursework import CourseworkCourse as Course, CourseworkMaterial as Material, CourseworkMember as Member
from app.rag.index import DIMENSIONS, CourseIndex
from app.rag.milvus import MilvusStore
from app.rag.service import CourseRetrieval


class CourseAccessTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        with engine.begin() as db:
            db.exec_driver_sql("CREATE TABLE users (user_id INTEGER PRIMARY KEY, email TEXT, status TEXT)")
            db.exec_driver_sql("INSERT INTO users VALUES (1,'a@test.edu','ACTIVE'),(2,'b@test.edu','ACTIVE')")
            for table in (Course.__table__, Member.__table__, Material.__table__):
                table.create(db)
        self.factory = sessionmaker(engine)

    def test_bootstrap_first_teacher_is_atomic_and_idempotent(self):
        with self.assertRaises(ValueError), self.factory.begin() as db:
            course_admin.bootstrap(db, "unknown@test.edu", "Course A")
        with self.factory.begin() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Course)), 0)
            cid = course_admin.bootstrap(db, " A@TEST.EDU ", "Course A")
        with self.factory.begin() as db:
            self.assertEqual(course_admin.bootstrap(db, "a@test.edu", "Course A"), cid)
            self.assertEqual(db.get(Member, (cid, 1)).role, "teacher")
            with self.assertRaises(ValueError):
                course_admin.bootstrap(db, "b@test.edu", "Course B")
            self.assertEqual(db.scalar(select(func.count()).select_from(Course)), 1)

    def test_command_requires_local_admin_before_connecting(self):
        with patch("sys.argv", ["cli", "bootstrap", "--email", "a@test.edu", "--title", "A"]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(course_admin, "build_database_engine") as connect, self.assertRaises(SystemExit):
            course_admin.main()
        connect.assert_not_called()

    def test_routes_and_tool_share_grants_across_courses_and_file_versions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.pdf").write_bytes(b"first")
            (root / "b.pdf").write_bytes(b"second")
            hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}
            with self.factory.begin() as db:
                for cid, source in [(1, "a.pdf"), (2, "b.pdf")]:
                    db.add(Course(id=cid, title=source))
                    db.add(Member(course_id=cid, user_id=cid, role="student"))
                    db.flush()
                    course_admin.bind_files(db, cid, [root / source, root / source])
            index = CourseIndex.__new__(CourseIndex)
            index.source_versions = hashes
            index.child_sources = {"a": "a.pdf", "b": "b.pdf"}
            index.resolver = SimpleNamespace(parents={
                name: {"source": name, "source_refs": [{"page": 1, "source_sha256": sha}]}
                for name, sha in hashes.items()
            })
            service = CourseRetrieval(index, "", client=Mock())
            service.retrieve = AsyncMock(return_value={"status": "retrieved"})
            app = FastAPI()
            app.include_router(router)
            app.state.runtime = SimpleNamespace(session_factory=self.factory)
            app.state.course_retrieval = service
            user = SimpleNamespace(user_id=1)
            app.dependency_overrides[require_current_user] = lambda: user
            run = SimpleNamespace(admission_snapshot=user, attempt_state=SimpleNamespace(
                session_factory=self.factory, assignment_context=None
            ))
            with TestClient(app) as client, patch("app.api.course_sources.ROOT", root), \
                 patch("app.rag.service.require_chat_run_dependencies", return_value=run):
                for uid, allowed, denied in [(1, "a.pdf", "b.pdf"), (2, "b.pdf", "a.pdf")]:
                    user.user_id = uid
                    for endpoint in ("view", "file"):
                        url = "/api/v1/course-sources/" + endpoint
                        self.assertEqual(client.get(url, params={"source": allowed, "page": 1}).status_code, 200)
                        self.assertEqual(client.get(url, params={"source": denied, "page": 1}).status_code, 404)
                    asyncio.run(service.retrieve_for_chat("question"))
                    service.retrieve.assert_awaited_with("question", allowed_ids={allowed[0]})
                run.attempt_state.assignment_context = {"course_id": 1}
                service.retrieve.reset_mock()
                self.assertEqual(asyncio.run(service.retrieve_for_chat("q"))["passages"], [])
                run.attempt_state.assignment_context = None
                index.source_versions["b.pdf"] = "new-version"
                self.assertEqual(asyncio.run(service.retrieve_for_chat("q"))["passages"], [])
                service.retrieve.assert_not_awaited()
                self.assertEqual(client.get("/api/v1/course-sources/file?source=b.pdf&page=1").status_code, 404)

    def test_search_filters_before_top_k_and_rejects_unexpected_milvus_rows(self):
        index = CourseIndex.__new__(CourseIndex)
        index._milvus = None
        index.resolver = SimpleNamespace(snapshot_id="s")
        index.ids = ["private", "visible"]
        index.matrix = np.eye(2, DIMENSIONS, dtype=np.float32)
        hits = index.search(index.matrix[0], top_k=1, allowed_ids={"visible"})
        self.assertEqual([hit["child_id"] for hit in hits], ["visible"])
        store = MilvusStore.__new__(MilvusStore)
        store.row_order = {"private": 0, "visible": 1}
        store.snapshot_id = store.collection = "s"
        store._post = Mock(return_value=[{"id": "private", "distance": 1.0}])
        with self.assertRaises(ValueError):
            store.search(index.matrix[0], allowed_ids={"visible"})
        self.assertEqual(store._post.call_args.kwargs["filter"], 'id in ["visible"]')
