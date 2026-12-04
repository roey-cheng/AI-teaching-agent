"""Recover native PDF text into derived files without rerunning Docling or models."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.metadata
from copy import deepcopy
from pathlib import Path

from .common import (
    ImportProblem,
    Limits,
    atomic_json,
    atomic_text,
    digest_file,
    read_json,
    safe_source,
)
from .native_text import compare_native_text, extract_native_pages, repeated_footer_labels
from .pipeline import cache_key, valid_cache


def page_gaps(source: str, page: dict) -> list[dict]:
    """Evidence for follow-up, never a verdict that OCR/vision has succeeded."""
    gaps = []
    empty_tables = [
        e["id"]
        for e in page["elements"]
        if e.get("kind") == "table"
        and not e.get("text", "").strip()
        and not any(str(c.get("text", "")).strip() for c in e.get("cells", []))
    ]
    if empty_tables:
        gaps.append(
            {
                "source": source,
                "page": page["number"],
                "kind": "empty_table",
                "element_ids": empty_tables,
                "regions": [
                    {"element_id": e["id"], "bbox": e.get("bbox")}
                    for e in page["elements"]
                    if e["id"] in empty_tables
                ],
                "next_step": "check_table_structure_then_vision",
                "reason": "Table regions have neither text nor cell contents.",
            }
        )
    stats = page.get("native_stats", {})
    if stats.get("text_chars", 0) < 80 and stats.get("largest_image_coverage", 0) >= 0.55:
        gaps.append(
            {
                "source": source,
                "page": page["number"],
                "kind": "image_dominant",
                "evidence": {
                    "native_text_chars": stats.get("text_chars", 0),
                    "largest_image_coverage": stats.get("largest_image_coverage", 0),
                },
                "next_step": "distinguish_image_text_from_diagram",
                "reason": "Little native text and a large image; this alone cannot distinguish a scan from a diagram.",
            }
        )
    return gaps


def recover_document(document: dict, native_pages: list[dict], source: str) -> tuple[dict, dict]:
    if len(document["pages"]) != len(native_pages):
        raise ImportProblem("native_page_count_mismatch")
    derived = deepcopy(document)
    recovered_pages = []
    comparisons = []
    gaps = []
    footer_labels = repeated_footer_labels(native_pages)
    for page, native in zip(derived["pages"], native_pages, strict=True):
        if page["number"] != native["number"]:
            raise ImportProblem("native_page_number_mismatch")
        comparison = compare_native_text(
            native["text"],
            page["elements"],
            page_number=page["number"],
            footer_labels=footer_labels,
        )
        # Preserve the full native reading as a second source, including low-signal
        # fragments. Do not splice uncertain partial matches into ordered code/text.
        page["native_text"] = native["text"]
        page["native_text_comparison"] = comparison
        if comparison["missing_lines"] and not any(
            source["normalized_text"] for source in comparison["comparison_sources"]
        ):
            page["elements"].append(
                {
                    "id": f"p{page['number']}-native-text-fallback",
                    "kind": "text",
                    "text": native["text"],
                    "bbox": None,
                    "route": "native_text",
                    "provenance": "pdf_native_text_layer",
                    "reasons": ["native_text_recovered_without_layout"],
                    "warnings": ["reading_order_and_visibility_not_verified"],
                }
            )
            page["warnings"] = [
                warning
                for warning in page.get("warnings", [])
                if warning != "native_text_not_retained_review_page"
            ]
            recovered_pages.append(page["number"])
        comparisons.append({"page": page["number"], **comparison})
        gaps.extend(page_gaps(source, page))
    derived["publishable"] = False
    return derived, {"recovered_pages": recovered_pages, "comparisons": comparisons, "gaps": gaps}


def audit(source: Path, parsed: Path, output: Path, *, extractor=extract_native_pages) -> dict:
    source, parsed, output = (p.absolute() for p in (source, parsed, output))
    for root in (source, parsed, output):
        if any(p.is_symlink() for p in (root, *root.parents)):
            raise ImportProblem("symlink_root_not_allowed")
    source, parsed, output = (p.resolve() for p in (source, parsed, output))
    if any(output.is_relative_to(p) or p.is_relative_to(output) for p in (source, parsed)):
        raise ImportProblem("audit_output_must_be_separate")
    if not source.is_dir() or not parsed.is_dir():
        raise ImportProblem("audit_input_missing")
    manifest = read_json(parsed / "manifest.json")
    if manifest.get("schema_version") != 1:
        raise ImportProblem("unsupported_manifest_version")
    output.mkdir(parents=True, exist_ok=True)
    if any(p.is_symlink() for p in output.rglob("*")):
        raise ImportProblem("symlink_output_not_allowed")
    engine = {
        "pdfium": importlib.metadata.version("pypdfium2"),
        "code": hashlib.sha256(
            Path(__file__).read_bytes() + Path(__file__).with_name("native_text.py").read_bytes()
        ).hexdigest(),
    }
    rows, gaps = [], []
    with (output / ".audit.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ImportProblem("audit_output_in_use") from None
        for row in manifest["files"]:
            if row.get("format") != "pdf":
                continue
            entry = {"source": row["source"], "status": "failed"}
            try:
                if not row.get("object"):
                    raise ImportProblem("parsed_document_missing")
                original = safe_source(source, row["source"])
                base = safe_source(parsed, row["object"])
                if digest_file(original) != row["sha256"]:
                    raise ImportProblem("source_changed_rescan_required")
                expected_object = "objects/" + cache_key(
                    row, manifest["engine"], Limits(**manifest["limits"])
                )
                if row["object"] != expected_object:
                    raise ImportProblem("parsed_source_binding_mismatch")
                if not valid_cache(base):
                    raise ImportProblem("parsed_cache_invalid")
                binding = {
                    "source_sha256": row["sha256"],
                    "base_object": row["object"],
                    "base_result_sha256": digest_file(base / "result.json"),
                    "engine": engine,
                }
                key = hashlib.sha256(str(sorted(binding.items())).encode()).hexdigest()
                folder = output / "documents" / key
                marker = folder / "complete.json"
                cached = False
                if marker.is_file():
                    try:
                        saved = read_json(marker)
                        cached = (
                            saved.get("binding") == binding
                            and all(
                                digest_file(safe_source(folder, name)) == sha
                                for name, sha in saved.get("files", {}).items()
                            )
                            and set(saved.get("files", {}))
                            == {"native.json", "document-with-native-text.json"}
                        )
                    except (OSError, ValueError, KeyError, TypeError, ImportProblem):
                        cached = False
                if cached:
                    evidence = read_json(folder / "native.json")
                else:
                    document = read_json(base / "result.json")
                    native_pages = extractor(original)
                    if digest_file(original) != row["sha256"]:
                        raise ImportProblem("source_changed_during_audit")
                    derived, evidence = recover_document(document, native_pages, row["source"])
                    if len(native_pages) != row["page_count"]:
                        raise ImportProblem("native_page_count_mismatch")
                    evidence.update(binding=binding, source=row["source"], pages=native_pages)
                    derived["native_recovery"] = {
                        "binding": binding,
                        "assets": "Asset paths still refer to the base_object under the original parsed output.",
                        "partial_text": "Unmatched lines are candidates, not verified omissions. Full native text is preserved separately.",
                    }
                    folder.mkdir(parents=True, exist_ok=True)
                    atomic_json(folder / "native.json", evidence)
                    atomic_json(folder / "document-with-native-text.json", derived)
                    atomic_json(
                        marker,
                        {
                            "binding": binding,
                            "files": {
                                name: digest_file(folder / name)
                                for name in ("native.json", "document-with-native-text.json")
                            },
                        },
                    )
                differences = [
                    c["page"]
                    for c in evidence["comparisons"]
                    if c["missing_lines"] and c["page"] not in evidence["recovered_pages"]
                ]
                entry.update(
                    status="cached" if cached else "recovered",
                    pages=len(evidence["pages"]),
                    native_text_pages=sum(bool(p["text"].strip()) for p in evidence["pages"]),
                    recovered_pages=evidence["recovered_pages"],
                    unmatched_candidate_pages=differences,
                    document=(folder / "document-with-native-text.json")
                    .relative_to(output)
                    .as_posix(),
                    native=(folder / "native.json").relative_to(output).as_posix(),
                )
                gaps.extend(evidence["gaps"])
            except ImportProblem as error:
                entry["error"] = str(error)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                entry["error"] = "native_read_or_output_failed"
            rows.append(entry)
            print(f"{entry['status']}: {row['source']}", flush=True)
        successful = [r for r in rows if r["status"] != "failed"]
        summary = {
            "schema_version": 1,
            "documents": rows,
            "pdf_documents": len(rows),
            "successful_documents": len(successful),
            "pages": sum(r["pages"] for r in successful),
            "native_text_pages": sum(r["native_text_pages"] for r in successful),
            "recovered_pages": sum(len(r["recovered_pages"]) for r in successful),
            "unmatched_candidate_pages": sum(
                len(r["unmatched_candidate_pages"]) for r in successful
            ),
            "priority_gap_pages": len({(g["source"], g["page"]) for g in gaps}),
            "empty_table_elements": sum(len(g.get("element_ids", [])) for g in gaps),
            "image_dominant_pages": sum(g["kind"] == "image_dominant" for g in gaps),
            "external_api_calls": 0,
            "publishable": False,
            "limits": [
                "Native text presence/matching does not verify visual completeness or reading order.",
                "The priority gap list is not an exhaustive list of all visual content requiring understanding.",
                "Repeated/small images and other assets are preserved, never silently discarded.",
                "Existing parse caches and review decisions are not changed.",
            ],
        }
        atomic_json(output / "gaps.json", gaps)
        atomic_json(output / "summary.json", summary)
        report = [
            "PDF 原生提取补全与缺口检查",
            "",
            f"成功读取 {len(successful)}/{len(rows)} 份 PDF，{summary['pages']} 页。",
            f"已保留全文的页面：{summary['native_text_pages']}；原结果无文字而补回：{summary['recovered_pages']} 页。",
            f"其他文字对照差异候选：{summary['unmatched_candidate_pages']} 页（不等于已确认漏提，未自动拼接进正文）。",
            f"优先缺口：{summary['priority_gap_pages']} 页；空表格 {summary['empty_table_elements']} 个；大图少文字 {summary['image_dominant_pages']} 页，类别可能重叠。",
            "模型/API 调用：0。原解析和审核决定保留。图片路径仍指向原解析缓存。",
            "优先清单不代表其余页面已完整；文字对齐不验证图意、可见性、阅读顺序。",
            "",
            "已补回：",
            *[
                f"{r['source']}：第 {', '.join(map(str, r['recovered_pages']))} 页"
                for r in successful
                if r["recovered_pages"]
            ],
            "",
            "优先缺口：",
            *[f"{g['source']} 第 {g['page']} 页：{g['kind']} -> {g['next_step']}" for g in gaps],
        ]
        atomic_text(output / "report.txt", "\n".join(report) + "\n")
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--parsed", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        summary = audit(args.source, args.parsed, args.output)
        print(
            f"Pages: {summary['pages']}; priority gaps: {summary['priority_gap_pages']}; API calls: 0"
        )
        return int(summary["successful_documents"] != summary["pdf_documents"])
    except (ImportProblem, OSError, ValueError, KeyError, TypeError) as error:
        print(str(error) if isinstance(error, ImportProblem) else "native_audit_failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
