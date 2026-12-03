"""Attach checked gap-review evidence to independent, non-publishable documents."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote

from .common import ImportProblem, atomic_json, atomic_text, digest_file, read_json, safe_source


def _read(path: Path, inputs: dict) -> object:
    before = digest_file(path)
    value = read_json(path)
    if digest_file(path) != before:
        raise ImportProblem("repair_input_changed")
    inputs[path] = before
    return value


def _review_valid(review: dict) -> bool:
    if review.get("route") not in {"vision", "native", "exclude_false_table", "ocr"}:
        return False
    if not all(
        isinstance(review.get(key), str) for key in ("id", "source", "reason", "content_markdown")
    ):
        return False
    if not isinstance(review.get("verified_against_image"), bool):
        return False
    if not isinstance(review.get("uncertainties"), list) or not all(
        isinstance(value, str) for value in review["uncertainties"]
    ):
        return False
    if not isinstance(review.get("tables"), list) or not isinstance(review.get("relations"), list):
        return False
    for table in review["tables"]:
        if not isinstance(table, dict) or not isinstance(table.get("title"), str):
            return False
        if not isinstance(table.get("headers"), list) or not all(
            isinstance(value, str) for value in table["headers"]
        ):
            return False
        if not isinstance(table.get("rows"), list) or not all(
            isinstance(row, list) and all(isinstance(value, str) for value in row)
            for row in table["rows"]
        ):
            return False
    return all(
        isinstance(relation, dict)
        and all(
            isinstance(relation.get(key), str) for key in ("from", "to", "relation", "evidence")
        )
        for relation in review["relations"]
    )


def _load_document(audit_dir: Path, row: dict, inputs: dict) -> tuple[dict, dict]:
    document_path = safe_source(audit_dir, row["document"])
    native_path = safe_source(audit_dir, row["native"])
    if document_path.parent != native_path.parent:
        raise ImportProblem("audit_document_binding_mismatch")
    marker = _read(safe_source(document_path.parent, "complete.json"), inputs)
    document = _read(document_path, inputs)
    native = _read(native_path, inputs)
    if (
        set(marker["files"]) != {"native.json", "document-with-native-text.json"}
        or marker["files"].get(document_path.name) != inputs[document_path]
        or marker["files"].get(native_path.name) != inputs[native_path]
        or marker["binding"] != native["binding"]
        or marker["binding"] != document["native_recovery"]["binding"]
        or native["source"] != row["source"]
    ):
        raise ImportProblem("audit_document_binding_mismatch")
    numbers = [page["number"] for page in document["pages"]]
    native_numbers = [page["number"] for page in native["pages"]]
    if (
        any(type(number) is not int or number < 1 for number in numbers)
        or len(set(numbers)) != len(numbers)
        or numbers != native_numbers
        or len(numbers) != row["pages"]
    ):
        raise ImportProblem("audit_page_binding_mismatch")
    return document, native


def repair(source: Path, audit_dir: Path, batch: Path, output: Path) -> dict:
    roots = [path.absolute() for path in (source, audit_dir, batch, output)]
    if any(parent.is_symlink() for root in roots for parent in (root, *root.parents)):
        raise ImportProblem("symlink_root_not_allowed")
    source, audit_dir, batch, output = (path.resolve() for path in roots)
    if any(
        output.is_relative_to(root) or root.is_relative_to(output) for root in (source, audit_dir)
    ):
        raise ImportProblem("repair_output_must_be_separate")
    if batch.is_relative_to(output):
        raise ImportProblem("repair_output_must_not_replace_batch")
    if not all(root.is_dir() for root in (source, audit_dir, batch)):
        raise ImportProblem("repair_input_missing")

    inputs = {}
    audit_summary = _read(safe_source(audit_dir, "summary.json"), inputs)
    if audit_summary.get("schema_version") != 1:
        raise ImportProblem("unsupported_audit_version")
    rows = {row["source"]: row for row in audit_summary["documents"]}
    if len(rows) != len(audit_summary["documents"]):
        raise ImportProblem("duplicate_audit_source")
    pages = _read(safe_source(batch, "pages.json"), inputs)
    if not isinstance(pages, list) or not pages:
        raise ImportProblem("invalid_gap_pages")
    ids = [page["id"] for page in pages]
    if any(not isinstance(identifier, str) or not identifier for identifier in ids):
        raise ImportProblem("invalid_gap_id")
    if len(set(ids)) != len(ids):
        raise ImportProblem("duplicate_gap_id")
    if len({(page["source"], page["page"]) for page in pages}) != len(pages):
        raise ImportProblem("duplicate_gap_page")

    reviews = []
    for name in ("visual-p01-p08.json", "visual-p09-p16.json"):
        part = _read(safe_source(batch, name), inputs)
        if not isinstance(part, list) or not all(
            isinstance(item, dict) and _review_valid(item) for item in part
        ):
            raise ImportProblem("invalid_gap_review")
        reviews.extend(part)
    review_by_id = {review["id"]: review for review in reviews}
    if len(review_by_id) != len(reviews):
        raise ImportProblem("duplicate_review_id")
    if set(review_by_id) != set(ids):
        raise ImportProblem("gap_review_coverage_mismatch")

    documents, entries = {}, []
    report = ["# 缺口补充复核", "", "原解析及审核状态保留；补充内容不代表整份材料已经完整。", ""]
    for item in pages:
        review = review_by_id[item["id"]]
        name, number = item["source"], item["page"]
        if (
            type(number) is not int
            or number < 1
            or type(review["page"]) is not int
            or review["source"] != name
            or review["page"] != number
        ):
            raise ImportProblem("gap_review_page_mismatch")
        row = rows.get(name)
        if not row or row["status"] not in {"recovered", "cached"}:
            raise ImportProblem("audited_source_missing")
        if item["base_document"] != row["document"]:
            raise ImportProblem("gap_base_document_mismatch")
        if name not in documents:
            documents[name] = _load_document(audit_dir, row, inputs)
        document, native = documents[name]
        original = safe_source(source, name)
        source_sha = inputs.setdefault(original, digest_file(original))
        if source_sha != item["source_sha256"] or source_sha != native["binding"]["source_sha256"]:
            raise ImportProblem("gap_source_binding_mismatch")
        page = next((page for page in document["pages"] if page["number"] == number), None)
        native_page = next((page for page in native["pages"] if page["number"] == number), None)
        if (
            page is None
            or native_page is None
            or any(
                item[key] != page.get(key, {} if key == "native_stats" else "")
                for key in ("native_text", "elements", "native_stats")
            )
            or item["native_text"] != native_page["text"]
        ):
            raise ImportProblem("gap_page_snapshot_mismatch")
        preview = safe_source(batch, item["preview"])
        inputs[preview] = digest_file(preview)
        status = (
            "pending_ocr"
            if review["route"] == "ocr"
            else (
                "ai_checked"
                if review["verified_against_image"] and not review["uncertainties"]
                else "uncertain"
            )
        )
        supplement = {
            **deepcopy(review),
            "provenance": "codex_visual_review",
            "status": status,
            "source_sha256": source_sha,
            "base_document": row["document"],
            "preview": item["preview"],
            "preview_sha256": inputs[preview],
            "gap_evidence": deepcopy(item["gaps"]),
            "ocr_executed": False,
        }
        existing = page.setdefault("supplemental_extractions", [])
        matches = [entry for entry in existing if entry.get("id") == supplement["id"]]
        if matches and matches != [supplement]:
            raise ImportProblem("supplement_id_collision")
        if not matches:
            existing.append(supplement)
        document["publishable"] = False
        entries.append(
            {
                "id": item["id"],
                "source": name,
                "page": number,
                "route": review["route"],
                "status": status,
            }
        )
        link = quote(Path(os.path.relpath(preview, output)).as_posix(), safe="/.")
        report.extend(
            [
                f"## {item['id']} · {name} 第 {number} 页",
                "",
                f"状态：{status}；路线：{review['route']}。 [查看页面预览]({link})",
                "",
                review["reason"],
                "",
                review["content_markdown"],
                "",
            ]
        )
        if status == "pending_ocr":
            report.extend(["尚未执行 OCR；此页不能作为已完成的 OCR 提取。", ""])
        if review["uncertainties"]:
            report.extend(
                ["不确定项：", "", *[f"- {text}" for text in review["uncertainties"]], ""]
            )

    summary = {
        "schema_version": 1,
        "batch_pages": len(entries),
        "ai_checked_pages": sum(entry["status"] == "ai_checked" for entry in entries),
        "uncertain_pages": sum(entry["status"] == "uncertain" for entry in entries),
        "pending_ocr_pages": sum(entry["status"] == "pending_ocr" for entry in entries),
        "pages": entries,
        "documents": [
            {
                "source": name,
                "document": f"documents/{hashlib.sha256(name.encode()).hexdigest()}.json",
            }
            for name in documents
        ],
        "external_api_calls": 0,
        "current_assistant_usage_not_metered": True,
        "ocr_executed": False,
        "publishable": False,
        "review_state_changed": False,
        "cost_note": "本汇总器未调用外部 API；当前助手视觉处理用量未计量，不能据此声称模型总成本为零。",
        "assets_note": "原图片路径仍以 audit 文档的 native_recovery.binding.base_object 所指原解析缓存为基准。",
    }
    report[4:4] = [
        f"共 {len(entries)} 页：AI 已检查 {summary['ai_checked_pages']} 页，不确定 {summary['uncertain_pages']} 页，待 OCR {summary['pending_ocr_pages']} 页。",
        "",
        summary["cost_note"],
        "",
        "| 页面 | 路线 | 状态 |",
        "| --- | --- | --- |",
        *[f"| {entry['id']} | {entry['route']} | {entry['status']} |" for entry in entries],
        "",
    ]
    binding = {
        "input_sha256": {str(path): sha for path, sha in sorted(inputs.items())},
        "aggregator_sha256": digest_file(Path(__file__)),
    }
    if any(digest_file(path) != sha for path, sha in inputs.items()):
        raise ImportProblem("repair_input_changed")
    output.parent.mkdir(parents=True, exist_ok=True)
    with (output.parent / f".{output.name}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ImportProblem("repair_output_in_use") from None
        if output.exists():
            saved = read_json(safe_source(output, "complete.json"))
            expected_files = {
                "summary.json",
                "report.md",
                *[row["document"] for row in summary["documents"]],
            }
            if (
                saved.get("binding") != binding
                or set(saved.get("files", {})) != expected_files
                or any(
                    digest_file(safe_source(output, name)) != sha
                    for name, sha in saved["files"].items()
                )
            ):
                raise ImportProblem("repair_output_not_reusable")
            return read_json(safe_source(output, "summary.json"))
        temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}-", dir=output.parent))
        try:
            for row in summary["documents"]:
                atomic_json(temporary / row["document"], documents[row["source"]][0])
            atomic_text(temporary / "report.md", "\n".join(report).rstrip() + "\n")
            atomic_json(temporary / "summary.json", summary)
            files = {
                path.relative_to(temporary).as_posix(): digest_file(path)
                for path in temporary.rglob("*")
                if path.is_file()
            }
            atomic_json(temporary / "complete.json", {"binding": binding, "files": files})
            if any(digest_file(path) != sha for path, sha in inputs.items()):
                raise ImportProblem("repair_input_changed")
            temporary.rename(output)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "audit", "batch", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = repair(args.source, args.audit, args.batch, args.output)
        print(
            f"补充 {result['batch_pages']} 页；不确定 {result['uncertain_pages']} 页；待 OCR {result['pending_ocr_pages']} 页。"
        )
        return 0
    except (ImportProblem, OSError, ValueError, KeyError, TypeError) as error:
        print(str(error) if isinstance(error, ImportProblem) else "gap_repair_failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
