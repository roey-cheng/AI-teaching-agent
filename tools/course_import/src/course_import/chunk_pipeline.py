"""Produce a self-contained, unpublished chunk snapshot without modifying inputs."""

from __future__ import annotations

import fcntl
import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from .chunk_inputs import load_inputs
from .chunk_schema import POLICY_VERSION, SCHEMA_VERSION, ChunkConfig, stable_id
from .chunk_tokenizer import load_tokenizer, tokenizer_metadata
from .common import ImportProblem, atomic_json, atomic_text, digest_file, read_json


def _jsonl(path, records):
    atomic_text(
        path,
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records),
    )


def _distribution(values):
    if not values:
        return {"count": 0, "min": 0, "median": 0, "p95": 0, "max": 0}
    values = sorted(values)
    return {
        "count": len(values),
        "min": values[0],
        "median": values[len(values) // 2],
        "p95": values[min(len(values) - 1, int(len(values) * 0.95))],
        "max": values[-1],
    }


def _code_version():
    root = Path(__file__).parent
    files = sorted([*root.glob("chunk_*.py"), *root.glob("chunk_*.json")])
    return {path.name: digest_file(path) for path in files}


def assemble(documents, config, counter, tokenizer_fingerprint, *, boundary_planner=None):
    from .chunk_canonical import normalize_document
    from .chunk_split import split_topics
    from .chunk_topics import plan_topics

    units, topics, parents, children, issues, coverage = [], [], [], [], [], []
    for entry in documents:
        canonical = normalize_document(
            entry["document"],
            source=entry["source"],
            source_sha256=entry["source_sha256"],
            document_revision=entry["document_revision"],
            review=entry.get("review"),
        )
        plan = plan_topics(canonical["units"], config, boundary_planner=boundary_planner)
        split = split_topics(
            canonical["units"],
            plan["topics"],
            config,
            counter,
            tokenizer_fingerprint=tokenizer_fingerprint,
        )
        units.extend(canonical["units"])
        topics.extend(plan["topics"])
        parents.extend(split["parents"])
        children.extend(split["children"])
        coverage.extend(canonical["coverage"])
        for issue in canonical["issues"] + plan["issues"] + split["issues"]:
            issues.append({"source": entry["source"], **issue})
    return {
        "units": units,
        "topics": topics,
        "parents": parents,
        "children": children,
        "issues": issues,
        "coverage": coverage,
    }


def summarize(result, documents):
    gap_pages, provisional_pages, uncertain_pages, pending_pages = (
        set(),
        set(),
        set(),
        set(),
    )
    unit_by_id = {u["id"]: u for u in result["units"]}
    for u in result["units"]:
        if u["quality"] in {"uncertain", "pending"}:
            gap_pages.add((u["source"], u["page"]))
        if u["quality"] == "uncertain":
            uncertain_pages.add((u["source"], u["page"]))
        if u["quality"] == "pending":
            pending_pages.add((u["source"], u["page"]))
    for topic in result["topics"]:
        if topic["boundary_state"] != "confirmed":
            for identifier in topic["unit_ids"]:
                u = unit_by_id[identifier]
                provisional_pages.add((u["source"], u["page"]))
    all_pages = {(d["source"], p["number"]) for d in documents for p in d["document"]["pages"]}
    generated = {
        (u["source"], u["page"])
        for u in result["units"]
        if u["quality"] == "usable" and u["text"].strip()
    }
    return {
        "pdf_documents": len(documents),
        "pages": len(all_pages),
        "supplemented_pages": sum(
            bool(p.get("supplemental_extractions"))
            for d in documents
            for p in d["document"]["pages"]
        ),
        "element_transcription_pages": len(
            {
                (u["source"], u["page"])
                for u in result["units"]
                if any(
                    ref.get("provenance")
                    in {
                        "assistant_visual_transcription",
                        "native_text_verified_against_image",
                    }
                    for ref in u["source_refs"]
                )
            }
        ),
        "pages_with_usable_content": len(generated),
        "pages_with_content_gaps": len(gap_pages),
        "pages_with_uncertain_text": len(uncertain_pages),
        "pages_with_pending_structure": len(pending_pages),
        "pages_with_provisional_grouping": len(provisional_pages),
        "pages_without_usable_content": len(all_pages - generated),
        "units_by_quality": dict(Counter(u["quality"] for u in result["units"])),
        "topics": len(result["topics"]),
        "cross_page_topics": sum(
            len({unit_by_id[identifier]["page"] for identifier in topic["unit_ids"]}) > 1
            for topic in result["topics"]
        ),
        "provisional_topics": sum(t["boundary_state"] != "confirmed" for t in result["topics"]),
        "parents": len(result["parents"]),
        "cross_page_parents": sum(
            len({ref["page"] for ref in parent["source_refs"] if "page" in ref}) > 1
            for parent in result["parents"]
        ),
        "partial_parents": sum(p["partial"] for p in result["parents"]),
        "children": len(result["children"]),
        "eligible_children": sum(c["eligible"] for c in result["children"]),
        "oversize_children": sum(c["oversize"] for c in result["children"]),
        "parent_tokens": _distribution([p["token_count"] for p in result["parents"]]),
        "child_tokens": _distribution(
            [c["token_count"] for c in result["children"] if c["eligible"]]
        ),
        "issues_by_kind": dict(
            Counter(i.get("kind", i.get("code", "unspecified")) for i in result["issues"])
        ),
    }


def _report(manifest, result):
    s, cost = manifest["summary"], manifest["boundary_usage"]
    lines = [
        "# 父子切片生成报告",
        "",
        f"版本：`{manifest['snapshot_id']}`",
        "",
        "所有产物均未发布；本轮未建立 Embedding、向量索引或聊天接口。",
        "",
        f"处理 {s['pdf_documents']} 份 PDF、{s['pages']} 页，其中 {s['supplemented_pages']} 页有既有补充。",
        f"本次另有 {s['element_transcription_pages']} 页采用了与原图哈希绑定的元素转录。",
        f"生成 {s['topics']} 个主题、{s['parents']} 个父块、{s['children']} 个子块；默认可用子块 {s['eligible_children']} 个。",
        f"本批实际跨页主题 {s['cross_page_topics']} 个，跨页父块 {s['cross_page_parents']} 个。支持跨页的测试通过不等于本批已经确认跨页合并。",
        "",
        "| 覆盖指标（可以重叠） | 页数 |",
        "| --- | ---: |",
        f"| 有可用正文 | {s['pages_with_usable_content']} |",
        f"| 存在内容缺口/不确定内容 | {s['pages_with_content_gaps']} |",
        f"| 其中含不确定文字/补充 | {s['pages_with_uncertain_text']} |",
        f"| 其中含尚未转录的图片/结构 | {s['pages_with_pending_structure']} |",
        f"| 分组待确定 | {s['pages_with_provisional_grouping']} |",
        f"| 没有可用正文（包括排除项） | {s['pages_without_usable_content']} |",
        "",
        "未转录图片中可能包含校徽、装饰和重复截图；该数量是保守标记，不是要求人工逐页核对的待办数量。原生差异候选仅作证据，不表示已经确认漏字。元素覆盖和纠错关系见 coverage.jsonl；未采用原文见 units.jsonl。",
        "",
        f"父块 tokens：{s['parent_tokens']}；默认子块 tokens：{s['child_tokens']}。标题和文件名前缀计入预算。",
        f"部分上下文父块 {s['partial_parents']} 个；待确定主题 {s['provisional_topics']} 个；超长子块 {s['oversize_children']} 个。",
        "",
        f"边界客户端累计请求 {cost['request_count']} 次，累计估算计费/未结算预留 ${cost['spent_usd']:.6f}；预算上限 $0.10，次数上限 20（包含重试）。",
        "这是该状态目录的 API 账本，不包括开发助手、历史视觉补充或 OCR 的费用；不是账户结算账单。规则归并和父块回取没有模型调用。",
        "",
        "| 问题类型 | 数量 |",
        "| --- | ---: |",
        *[f"| {kind} | {count} |" for kind, count in sorted(s["issues_by_kind"].items())],
        "",
        "输入摘要见 manifest.json；生成前后校验一致，原解析及审核文件未改写。",
        "给定子块命中的离线回取验证不衡量语义检索准确率。",
        "",
        "## 示例父块",
        "",
    ]
    selected = []
    for parent in result["parents"]:
        if parent["quality"] == "usable" and (
            parent["source"] == "JTable.pdf" or len(selected) < 2
        ):
            selected.append(parent)
        if len(selected) >= 7:
            break
    for parent in selected:
        pages = sorted({r.get("page") for r in parent["source_refs"] if r.get("page") is not None})
        lines.extend(
            [
                f"- `{parent['id']}`：{parent['source']}，页 {pages}，主题 {' > '.join(parent['title_path'])}，{parent['token_count']} tokens，partial={parent['partial']}。"
            ]
        )
    return "\n".join(lines) + "\n"


def build_chunks(
    *,
    source: Path,
    parsed: Path,
    audit: Path,
    repaired: Path,
    output: Path,
    tokenizer: Path,
    config: ChunkConfig | None = None,
    include=None,
    preservation=None,
    boundary_planner=None,
):
    config = (config or ChunkConfig()).validate()
    roots = [Path(p).absolute() for p in (source, parsed, audit, repaired, output, tokenizer)]
    if any(p.is_symlink() for root in roots for p in (root, *root.parents)):
        raise ImportProblem("symlink_root_not_allowed")
    source, parsed, audit, repaired, output, tokenizer = (p.resolve() for p in roots)
    if any(
        output.is_relative_to(p) or p.is_relative_to(output)
        for p in (source, parsed, audit, repaired)
    ):
        raise ImportProblem("chunk_output_must_be_separate")
    output.parent.mkdir(parents=True, exist_ok=True)
    with (output.parent / ("." + output.name + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ImportProblem("chunk_output_in_use") from None
        metadata = tokenizer_metadata(tokenizer)
        counter = load_tokenizer({**metadata, "path": str(tokenizer)})
        inputs = load_inputs(
            source, parsed, audit, repaired, include=include, preservation=preservation
        )
        snapshot = inputs["snapshot"]
        snapshot.track(tokenizer, "tokenizer/tokenizer.json")
        code = _code_version()
        result = assemble(
            inputs["documents"],
            config,
            counter,
            metadata["fingerprint"],
            boundary_planner=boundary_planner,
        )
        result["issues"] = inputs["issues"] + result["issues"]
        summary = summarize(result, inputs["documents"])
        plan_version = stable_id("plan", result["topics"])
        snapshot_id = stable_id(
            "snapshot", snapshot.labels, config.to_dict(), code, metadata, plan_version
        )
        for kind in ("parents", "children"):
            for record in result[kind]:
                record["snapshot_id"] = snapshot_id
        ledger = {"request_count": 0, "spent_usd": 0.0}
        if boundary_planner is not None:
            ledger_path = boundary_planner.state_dir / "ledger.json"
            if ledger_path.exists():
                ledger = read_json(ledger_path)
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "policy_version": POLICY_VERSION,
            "snapshot_id": snapshot_id,
            "config": config.to_dict(),
            "tokenizer": metadata,
            "code_sha256": code,
            "plan_version": plan_version,
            "input_sha256": snapshot.labels,
            "sources": [
                {k: d[k] for k in ("source", "source_sha256", "document_revision")}
                for d in inputs["documents"]
            ],
            "deferred_sources": inputs["deferred_sources"],
            "summary": summary,
            "publishable": False,
            "review_state_changed": False,
            "inputs_unchanged": True,
            "boundary_usage": {k: ledger[k] for k in ("request_count", "spent_usd")},
            "boundary_pricing": getattr(boundary_planner, "pricing", None),
            "file_hashes": {},
        }
        snapshot.verify()
        if _code_version() != code:
            raise ImportProblem("chunk_code_changed_during_build")
        if output.exists():
            from .chunk_resolve import ParentResolver

            existing = ParentResolver(output)
            if existing.snapshot_id != snapshot_id:
                raise ImportProblem("chunk_output_has_different_snapshot_choose_new_directory")
            return {**existing.manifest, "reused": True}
        stage = Path(tempfile.mkdtemp(prefix=".chunk-", dir=output.parent))
        try:
            (stage / "tokenizer").mkdir()
            shutil.copyfile(tokenizer, stage / metadata["path"])
            for kind, records in result.items():
                _jsonl(stage / (kind + ".jsonl"), records)
            atomic_text(stage / "report.md", _report(manifest, result))
            manifest["file_hashes"] = {
                p.relative_to(stage).as_posix(): digest_file(p)
                for p in sorted(stage.rglob("*"))
                if p.is_file()
            }
            atomic_json(stage / "manifest.json", manifest)
            from .chunk_resolve import ParentResolver

            ParentResolver(stage)
            snapshot.verify()
            stage.rename(output)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
        return manifest
