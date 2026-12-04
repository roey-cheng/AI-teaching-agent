"""Snapshot identity and deterministic lookup for the Milvus retrieval path."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from app.rag.index import DIMENSIONS
from app.rag.milvus import MilvusStore


class MilvusSearchTests(unittest.TestCase):
    def setUp(self):
        self.ids = ["first", "second", "third", "last"]
        self.store = MilvusStore("http://localhost:19530", {"snapshot_id": "test"}, self.ids)
        self.addCleanup(self.store.close)
        self.vector = np.ones(DIMENSIONS, dtype=np.float32)
        self.enterContext(
            patch.object(Path, "home", return_value=Path(self.enterContext(TemporaryDirectory())))
        )

    def test_score_ties_across_limit_use_source_row_order(self):
        hits = [
            {"id": child, "distance": score}
            for child, score in zip(reversed(self.ids), [1.0, 1.0, 1.0, 0.0], strict=True)
        ]

        def search(operation, collection, **params):
            self.assertEqual(operation, "entities/search")
            return hits[: params["limit"]]

        with patch.object(self.store, "_post", side_effect=search):
            result = self.store.search(self.vector, top_k=1)
        self.assertEqual(result, [{"snapshot_id": "test", "child_id": "second", "score": 1.0}])

    def test_missing_or_unknown_hits_fail_closed(self):
        for rows in ([], [{"id": "unknown", "distance": 1.0}, {"id": "first", "distance": 0.5}]):
            with (
                self.subTest(rows=rows),
                patch.object(self.store, "_post", return_value=rows),
                self.assertRaises(ValueError),
            ):
                self.store.search(self.vector, top_k=1)

    def test_reimport_rejects_corrupt_published_rows_without_writing(self):
        children = {cid: {"parent_id": "parent"} for cid in self.ids}
        index = SimpleNamespace(
            ids=self.ids,
            matrix=np.zeros((len(self.ids), DIMENSIONS), dtype=np.float32),
            resolver=SimpleNamespace(children=children),
        )
        rows = [{"id": cid, "parent_id": "wrong parent", "vector": self.vector} for cid in self.ids]
        with (
            patch.object(self.store, "verify"),
            patch.object(self.store, "_post", side_effect=[{"has": True}, rows]) as call,
            self.assertRaisesRegex(ValueError, "vector or parent verification failed"),
        ):
            self.store.import_index(index)
        self.assertEqual(
            [args.args[0] for args in call.call_args_list], ["collections/has", "entities/get"]
        )

    def test_simultaneous_import_cannot_modify_staging(self):
        with (
            patch.object(
                self.store, "_import_locked", side_effect=lambda _: self.store.import_index(None)
            ) as run,
            self.assertRaisesRegex(ValueError, "Another import"),
        ):
            self.store.import_index(None)
        run.assert_called_once()

    def test_resumes_missing_index_only_for_owned_staging(self):
        schema = {
            "description": self.store.collection,
            "fields": [
                {"name": "id", "type": "VarChar", "primaryKey": True},
                {"name": "parent_id", "type": "VarChar"},
                {
                    "name": "vector",
                    "type": "FloatVector",
                    "params": [{"key": "dim", "value": str(DIMENSIONS)}],
                },
            ],
        }
        index = {"fieldName": "vector", "indexType": "FLAT", "metricType": "COSINE"}
        stage = self.store.collection + "_staging"
        responses = [{"has": True}, schema, [], {}, [index], {}, {"loadState": "LoadStateLoaded"}]
        with patch.object(self.store, "_post", side_effect=responses) as calls:
            self.store._prepare_staging(stage)
        self.assertEqual(calls.call_args_list[3].args, ("indexes/create", stage))
        for response in (
            [{"has": True}, {**schema, "description": "other"}],
            [{"has": True}, schema, ["other"]],
        ):
            with (
                patch.object(self.store, "_post", side_effect=response) as calls,
                self.assertRaises(ValueError),
            ):
                self.store._prepare_staging(stage)
            self.assertNotIn("indexes/create", [call.args[0] for call in calls.call_args_list])
