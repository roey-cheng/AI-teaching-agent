import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.course_sources import router, source_file
from app.api.dependencies import require_current_user


class CourseSourceTests(unittest.TestCase):
    def test_source_binding_and_page_bounds(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.pdf"
            path.write_bytes(b"original")
            index = SimpleNamespace(
                resolver=SimpleNamespace(
                    parents={
                        "p": {
                            "source": "a.pdf",
                            "source_refs": [
                                {
                                    "page": 2,
                                    "source_sha256": hashlib.sha256(b"original").hexdigest(),
                                }
                            ],
                        }
                    }
                )
            )
            with patch("app.api.course_sources.ROOT", Path(folder)):
                self.assertEqual(source_file(index, "a.pdf", 2), path)
                for source, page in [("a.pdf", 3), ("../a.pdf", 2), ("missing.pdf", 2)]:
                    with self.assertRaises(HTTPException):
                        source_file(index, source, page)
                path.write_bytes(b"changed")
                with self.assertRaises(HTTPException) as error:
                    source_file(index, "a.pdf", 2)
                self.assertEqual(error.exception.status_code, 409)

    def test_route_requires_authentication(self):
        app = FastAPI()
        app.include_router(router)

        async def denied():
            raise HTTPException(401)

        app.dependency_overrides[require_current_user] = denied
        response = TestClient(app).get("/api/v1/course-sources/file?source=a.pdf&page=2")
        self.assertEqual(response.status_code, 401)
