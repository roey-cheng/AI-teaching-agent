"""Collect cached local OCR evidence, never approve content or diagram coverage."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path


def digest(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".ocr-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load(path):
    return json.loads(Path(path).read_text())


def within(root, relative):
    relative = Path(relative)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("unsafe_relative_path")
    path = root / relative
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("unsafe_asset_path")
    return path


def collect(root, manifest, output):
    import rapidocr
    from PIL import Image
    from rapidocr import RapidOCR

    rows = load(manifest)
    if not isinstance(rows, list) or len({row["sha256"] for row in rows}) != len(rows):
        raise ValueError("manifest_must_contain_unique_assets")
    engine_info = {name: importlib.metadata.version(name) for name in ("rapidocr", "onnxruntime")}
    package = Path(rapidocr.__file__).parent
    model_paths = sorted(package.glob("models/*.onnx"))
    if len(model_paths) < 3:
        raise ValueError("local_ocr_models_missing_no_download_permitted")
    binding = {
        "engine": engine_info,
        "processing": "rgba_composite_on_white_no_resize_v1",
        "model_sha256": {p.name: digest(p) for p in model_paths},
    }
    output.mkdir(parents=True, exist_ok=True)
    if (output / "engine.json").exists() and load(output / "engine.json") != binding:
        raise ValueError("ocr_engine_changed_choose_new_output")
    write_json(output / "engine.json", binding)
    engine = None
    records = []
    started = time.monotonic()
    input_sha = digest(manifest)
    for index, row in enumerate(rows, 1):
        sha = row["sha256"]
        destination = output / "records" / (sha + ".json")
        record = {
            "asset_sha256": sha,
            "asset_path": row["path"],
            "verified": False,
            "semantic_visual_coverage": False,
            "external_api_calls": 0,
        }
        try:
            path = within(root, row["path"])
            if digest(path) != sha:
                raise ValueError("asset_hash_mismatch")
            if destination.exists():
                cached = load(destination)
                if (
                    cached.get("binding") == binding
                    and cached.get("asset_sha256") == sha
                    and cached.get("status") == "ok"
                ):
                    records.append(
                        {
                            "sha256": sha,
                            "status": "ok",
                            "cached": True,
                            "lines": len(cached.get("texts", [])),
                        }
                    )
                    if index % 20 == 0 or index == len(rows):
                        print(
                            f"OCR {index}/{len(rows)} cached={sum(r['cached'] for r in records)} failures={sum(r['status'] != 'ok' for r in records)}",
                            flush=True,
                        )
                    continue
            prepared = output / "prepared" / (sha + ".png")
            prepared.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(path) as original:
                rgba = original.convert("RGBA")
                canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                canvas.alpha_composite(rgba)
                canvas.convert("RGB").save(prepared)
                pixels = list(rgba.size)
            if engine is None:
                engine = RapidOCR()
            item_started = time.monotonic()
            result = engine(str(prepared))
            elapsed = time.monotonic() - item_started
            texts = list(result.txts) if result.txts is not None else []
            scores = [float(score) for score in result.scores] if result.scores is not None else []
            boxes = result.boxes.tolist() if result.boxes is not None else []
            if not len(texts) == len(scores) == len(boxes):
                raise ValueError("ocr_output_length_mismatch")
            record.update(
                status="ok",
                binding=binding,
                prepared_sha256=digest(prepared),
                prepared_path=prepared.relative_to(output).as_posix(),
                image_pixels=pixels,
                texts=texts,
                text="\n".join(texts),
                scores=scores,
                boxes_in_image_pixels=boxes,
                elapsed_seconds=round(elapsed, 4),
                finished_at=datetime.now(UTC).isoformat(),
            )
        except Exception as error:  # noqa: BLE001 -- isolate OCR failures; never promote failed assets.
            record.update(
                status="failed",
                binding=binding,
                error_type=type(error).__name__,
                error_code=str(error) if isinstance(error, ValueError) else "local_ocr_failed",
                finished_at=datetime.now(UTC).isoformat(),
            )
        write_json(destination, record)
        records.append(
            {
                "sha256": sha,
                "status": record["status"],
                "cached": False,
                "lines": len(record.get("texts", [])),
            }
        )
        if index % 20 == 0 or index == len(rows):
            progress = {
                "completed": index,
                "total": len(rows),
                "counts": dict(Counter(r["status"] for r in records)),
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }
            write_json(output / "progress.json", progress)
            print("OCR " + json.dumps(progress), flush=True)
    summary = {
        "manifest_sha256": input_sha,
        "assets": len(rows),
        "counts": dict(Counter(r["status"] for r in records)),
        "cached": sum(r["cached"] for r in records),
        "external_api_calls": 0,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "records": records,
        "verified": False,
        "semantic_visual_coverage": False,
        "limitations": [
            "OCR scores do not prove text correctness.",
            "OCR does not establish arrow, table, layout or diagram semantics.",
        ],
    }
    write_json(output / "summary.json", summary)
    return summary


def fold_whitespace(value):
    """Comparison only: retain case, punctuation, digits and all code symbols."""
    return re.sub(r"\s+", " ", value).strip()


def match_native(root, manifest, output, audit):
    rows = load(manifest)
    summary = load(audit / "summary.json")
    documents = {}
    for row in summary["documents"]:
        path = within(audit, row["document"])
        documents[row["source"]] = (
            digest(path),
            {page["number"]: page for page in load(path)["pages"]},
        )
    records = []
    for row in rows:
        path = output / "records" / (row["sha256"] + ".json")
        if not path.exists():
            continue
        ocr = load(path)
        if ocr.get("status") != "ok" or ocr.get("asset_sha256") != row["sha256"]:
            continue
        for ref in row["refs"]:
            document_sha, pages = documents[ref["source"]]
            page = pages[ref["page"]]
            evidence = [
                {"element_id": element["id"], "field": "text", "text": element.get("text", "")}
                for element in page["elements"]
                if element.get("text", "").strip()
            ]
            evidence.append({"field": "native_text", "text": page.get("native_text", "")})
            matches, missing = [], []
            for index, text in enumerate(ocr["texts"]):
                needle = fold_whitespace(text)
                hits = []
                if len(needle) >= 2:
                    for item in evidence:
                        haystack = fold_whitespace(item["text"])
                        position = haystack.find(needle)
                        if position >= 0:
                            hits.append(
                                {
                                    "element_id": item.get("element_id"),
                                    "field": item["field"],
                                    "normalized_char_start": position,
                                    "normalized_char_end": position + len(needle),
                                }
                            )
                if hits:
                    matches.append({"line_index": index, "text": text, "hits": hits})
                else:
                    missing.append({"line_index": index, "text": text})
            records.append(
                {
                    "asset_sha256": row["sha256"],
                    "source_ref": ref,
                    "audit_document_sha256": document_sha,
                    "ocr_record_sha256": digest(path),
                    "matched_lines": matches,
                    "unmatched_lines": missing,
                    "all_ocr_text_found_candidate": bool(ocr["texts"]) and not missing,
                    "comparison": "whitespace_only_case_and_symbols_preserved",
                    "verified": False,
                    "semantic_visual_coverage": False,
                }
            )
    write_json(
        output / "native-match-candidates.json",
        {
            "manifest_sha256": digest(manifest),
            "records": records,
            "refs": len(records),
            "text_match_candidates": sum(r["all_ocr_text_found_candidate"] for r in records),
            "verified": False,
            "semantic_visual_coverage": False,
            "warning": "Matching text does not prove image redundancy or relational coverage; candidates only.",
        },
    )
    print(
        json.dumps(
            {
                "native_comparison_refs": len(records),
                "text_match_candidates": sum(r["all_ocr_text_found_candidate"] for r in records),
            }
        ),
        flush=True,
    )


def main():
    if sys.platform != "linux":
        raise SystemExit("Run this local OCR evidence tool on the WSL runtime only.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--audit", type=Path, default=Path("data/course_imports/native-audit-20261123")
    )
    parser.add_argument("--match-only", action="store_true")
    args = parser.parse_args()
    root = Path.cwd()
    if not args.match_only:
        collect(root, args.manifest, args.output)
    match_native(root, args.manifest, args.output, args.audit)


if __name__ == "__main__":
    main()
