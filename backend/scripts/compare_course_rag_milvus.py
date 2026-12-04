"""Compare the local Milvus migration with NumPy using cached course questions."""

import argparse
import json
import os
from pathlib import Path

from app.rag.index import CourseIndex
from scripts.check_course_rag import index_path, questions_and_vectors


def results(index, vector):
    children = [hit["child_id"] for hit in index.search(vector, top_k=20)]
    passages = index.context(vector)["passages"]
    return {
        "children": children,
        "parents": [p["parent_id"] for p in passages],
        "citations": [p["citation"] for p in passages],
    }


def compare(reference, candidate, questions, vectors):
    mismatches = []
    metrics = {name: {"hit_at_20": 0, "parent_recovered": 0} for name in ("numpy", "milvus")}
    for question in questions:
        vector = vectors[question["question"]]
        expected = set(question["relevant_child_ids"])
        parents = {reference.resolver.children[cid]["parent_id"] for cid in expected}
        baseline = results(reference, vector)
        migrated = results(candidate, vector)
        for name, result in (("numpy", baseline), ("milvus", migrated)):
            metrics[name]["hit_at_20"] += bool(expected.intersection(result["children"]))
            metrics[name]["parent_recovered"] += bool(parents.intersection(result["parents"]))
        changed = [field for field in baseline if baseline[field] != migrated[field]]
        if changed:
            mismatches.append({"question_id": question["id"], "fields": changed})
    return {
        "snapshot": reference.resolver.snapshot_id,
        "children": len(reference.ids),
        "questions": len(questions),
        "metrics": metrics,
        "mismatches": mismatches,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uri", required=True, help="Local Milvus service URI")
    parser.add_argument("--index", type=Path, default=os.getenv("RAG_INDEX_PATH") or index_path())
    args = parser.parse_args()
    questions, vectors = questions_and_vectors()
    baseline = CourseIndex(args.index)
    candidate = CourseIndex(
        args.index, milvus_uri=args.uri, milvus_token=os.getenv("RAG_MILVUS_TOKEN")
    )
    try:
        report = compare(baseline, candidate, questions, vectors)
    finally:
        candidate.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(bool(report["mismatches"]))


if __name__ == "__main__":
    raise SystemExit(main())
