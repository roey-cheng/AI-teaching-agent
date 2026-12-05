"""Publish immutable course snapshots and search them through the Milvus v2 REST API."""

import argparse
import hashlib
import json
import os
import time
from pathlib import Path

import httpx
import numpy as np

from app.core.runtime_lock import RuntimeAlreadyActiveError, RuntimeLock
from app.rag.index import DIMENSIONS, CourseIndex, normalized_query


class MilvusStore:
    def __init__(self, uri, manifest, ids, *, token=None):
        fingerprint = hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        self.collection = f"course_material_chunks_{fingerprint}"
        self.snapshot_id = manifest["snapshot_id"]
        self.row_order = {child_id: row for row, child_id in enumerate(ids)}
        self.client = httpx.Client(
            base_url=uri,
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=60.0,
            trust_env=False,
        )

    def close(self):
        self.client.close()

    def _post(self, operation, collection, **body):
        response = self.client.post(
            f"/v2/vectordb/{operation}", json={"collectionName": collection, **body}
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != 0:
            raise ValueError(
                f"Milvus {operation} failed ({payload.get('code')}): "
                f"{str(payload.get('message', ''))[:300]}"
            )
        return payload.get("data", {})

    def _check_binding(self, collection, *, prepare_index=False):
        metadata = self._post("collections/describe", collection)
        if metadata.get("description") != self.collection:
            raise ValueError("Milvus collection does not belong to this course snapshot")
        fields = {field["name"]: field for field in metadata["fields"]}
        vector = fields.get("vector", {})
        if (
            fields.get("id", {}).get("type") != "VarChar"
            or not fields["id"].get("primaryKey")
            or fields.get("parent_id", {}).get("type") != "VarChar"
            or vector.get("type") != "FloatVector"
            or not any(
                p["key"] == "dim" and int(p["value"]) == DIMENSIONS
                for p in vector.get("params", [])
            )
        ):
            raise ValueError("Milvus course collection schema mismatch")
        if prepare_index:
            names = self._post("indexes/list", collection)
            if not names:
                self._post(
                    "indexes/create",
                    collection,
                    indexParams=[
                        {
                            "indexName": "vector_index",
                            "fieldName": "vector",
                            "metricType": "COSINE",
                            "indexType": "FLAT",
                        }
                    ],
                )
            elif names != ["vector_index"]:
                raise ValueError("Unexpected index on Milvus staging collection")
        indexes = self._post("indexes/describe", collection, indexName="vector_index")
        if not any(
            idx.get("fieldName") == "vector"
            and idx.get("indexType") == "FLAT"
            and idx.get("metricType") == "COSINE"
            for idx in indexes
        ):
            raise ValueError("Milvus course snapshot requires a FLAT COSINE index")

    def _check_count(self, collection):
        result = self._post(
            "entities/query", collection, outputFields=["count(*)"], consistencyLevel="Strong"
        )
        if len(result) != 1 or int(result[0]["count(*)"]) != len(self.row_order):
            raise ValueError("Milvus course snapshot row count mismatch")

    def verify(self):
        self._check_binding(self.collection)
        self._check_count(self.collection)

    def search(self, vector, *, top_k=20, allowed_ids=None):
        data = [normalized_query(vector, top_k).tolist()]
        eligible = self.row_order if allowed_ids is None else self.row_order.keys() & allowed_ids
        size = len(eligible)
        filters = {} if size == len(self.row_order) else {"filter": "id in " + json.dumps(sorted(eligible))}
        limit = min(top_k + 1, size)
        while limit:
            rows = self._post(
                "entities/search",
                self.collection,
                data=data,
                annsField="vector",
                **filters,
                limit=limit,
                searchParams={"metricType": "COSINE"},
                consistencyLevel="Strong",
            )
            if len(rows) != limit or len({row["id"] for row in rows}) != limit:
                raise ValueError("Missing or duplicate Milvus search hits")
            hits = []
            for row in rows:
                child_id = row["id"]
                score = float(row["distance"])
                if child_id not in eligible or not np.isfinite(score):
                    raise ValueError("Invalid Milvus search hit")
                hits.append({"child_id": child_id, "score": score, "snapshot_id": self.snapshot_id})
            hits.sort(key=lambda hit: (-hit["score"], self.row_order[hit["child_id"]]))
            if limit == size or hits[top_k - 1]["score"] > hits[-1]["score"]:
                return hits[:top_k]
            # A tied boundary needs more candidates to reproduce the NumPy snapshot's row order.
            next_limit = min(limit * 2, size, 16384)
            if next_limit == limit:
                raise ValueError("Tie group exceeds Milvus search window")
            limit = next_limit
        return []

    def _prepare_staging(self, stage):
        if not self._post("collections/has", stage)["has"]:
            fields = [
                {
                    "fieldName": "id",
                    "dataType": "VarChar",
                    "isPrimary": True,
                    "elementTypeParams": {"max_length": "256"},
                },
                {
                    "fieldName": "parent_id",
                    "dataType": "VarChar",
                    "elementTypeParams": {"max_length": "256"},
                },
                {
                    "fieldName": "vector",
                    "dataType": "FloatVector",
                    "elementTypeParams": {"dim": str(DIMENSIONS)},
                },
            ]
            self._post(
                "collections/create",
                stage,
                description=self.collection,
                schema={"autoId": False, "enableDynamicField": False, "fields": fields},
                params={"consistencyLevel": "Strong"},
            )
        self._check_binding(stage, prepare_index=True)
        self._post("collections/load", stage)
        deadline = time.monotonic() + 90
        while self._post("collections/get_load_state", stage)["loadState"] != "LoadStateLoaded":
            if time.monotonic() >= deadline:
                raise ValueError("Milvus staging collection did not finish loading")
            time.sleep(0.5)

    def import_index(self, index):
        lock_path = (
            Path.home() / ".cache" / "ai-teaching-agent" / "milvus" / f"{self.collection}.lock"
        )
        try:
            with RuntimeLock(lock_path):
                return self._import_locked(index)
        except RuntimeAlreadyActiveError:
            raise ValueError("Another import of this course snapshot is running") from None

    def _import_locked(self, index):
        published = self._post("collections/has", self.collection)["has"]
        collection = self.collection if published else self.collection + "_staging"
        if published:
            self.verify()
        else:
            self._prepare_staging(collection)

        for start in range(0, len(index.ids), 64):
            ids = index.ids[start : start + 64]
            parents = {cid: index.resolver.children[cid]["parent_id"] for cid in ids}
            if not published:
                self._post(
                    "entities/upsert",
                    collection,
                    data=[
                        {"id": cid, "parent_id": parents[cid], "vector": v.tolist()}
                        for cid, v in zip(ids, index.matrix[start : start + len(ids)], strict=True)
                    ],
                )
            rows = self._post(
                "entities/get",
                collection,
                id=ids,
                outputFields=["id", "parent_id", "vector"],
                consistencyLevel="Strong",
            )
            if len(rows) != len(ids) or {row["id"] for row in rows} != set(ids):
                raise ValueError("Milvus import ID verification failed")
            for row in rows:
                cid = row["id"]
                vector = np.asarray(row["vector"], dtype=np.float32)
                if row["parent_id"] != parents[cid] or not np.array_equal(
                    vector, index.matrix[self.row_order[cid]]
                ):
                    raise ValueError("Milvus import vector or parent verification failed")

        if not published:
            self._post("collections/flush", collection)
            self._check_count(collection)
            self._post("collections/rename", collection, newCollectionName=self.collection)
            self.verify()
        return {"collection": self.collection, "children": len(index.ids), "reused": published}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", required=True, type=Path)
    parser.add_argument("--uri", default=os.getenv("RAG_MILVUS_URI", "http://127.0.0.1:19530"))
    args = parser.parse_args()
    index = CourseIndex(args.index)
    store = MilvusStore(args.uri, index.manifest, index.ids, token=os.getenv("RAG_MILVUS_TOKEN"))
    try:
        print(json.dumps(store.import_index(index)))
    finally:
        store.close()


if __name__ == "__main__":
    main()
