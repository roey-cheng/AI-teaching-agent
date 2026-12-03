"""Real-page acceptance and a portable original/parent/child comparison report."""

from __future__ import annotations

import argparse
import base64
import html
import json
from pathlib import Path

from .chunk_resolve import ParentResolver
from .common import ImportProblem, atomic_json, atomic_text

SOURCE = "Lab03Slides_Loops_static_methods.pdf"
CASES = [
    {
        "id": "sentinel",
        "name": "哨兵循环：原理 → 算法 → 实现与运行输出",
        "pages": [6, 7, 8],
        "outside": [5, 9],
        "child_needle": "while (grade != -1)",
        "required": [
            "indefinite repetition",
            "arbitrary number of students",
            "while (grade != -1)",
            "85.67",
        ],
        "roles": [
            "定义哨兵值、循环前先读、循环末尾再读",
            "同一道平均分题的算法与伪代码",
            "Java实现与截图中的运行输出",
        ],
        "reason": "6、7页的具体标题和章节结构一致；7、8页重复同一道平均分题述，8页继续给出实现。9页切换为计数循环。",
    },
    {
        "id": "for",
        "name": "for 循环：执行流程 → 语法与边界规则",
        "pages": [10, 11],
        "outside": [9, 12],
        "child_needle": "two semicolons",
        "required": ["declared and initialized", "two semicolons", "counter++"],
        "roles": [
            "初始化、条件、循环体、递增的执行顺序",
            "条件为假、变量作用域、分号及可选表达式",
        ],
        "reason": "两页的具体标题、章节和标题位置相同，后页继续补充同一语法的约束；12页是新的多个实例，没有满足重复题述证据。",
    },
    {
        "id": "methods",
        "name": "Java 方法模块：复用 → 调用与返回",
        "pages": [35, 36],
        "outside": [34, 37],
        "child_needle": "worker5",
        "required": ["Software reusability", "method call", "worker5"],
        "roles": [
            "方法复用、单一职责和隐藏实现",
            "caller/callee的调用返回，以及boss/worker层级图",
        ],
        "reason": "同一具体主题连续展开：先解释方法为何分模块，再解释模块怎样调用并返回。37页原页标题已变为Calling Methods。",
    },
]


def _pages(record):
    return sorted({ref["page"] for ref in record["source_refs"] if "page" in ref})


def verify_examples(bundle: Path):
    resolver = ParentResolver(bundle)
    topics = {
        t["id"]: t
        for t in (json.loads(line) for line in (bundle / "topics.jsonl").read_text().splitlines())
    }
    units = {
        u["id"]: u
        for u in (json.loads(line) for line in (bundle / "units.jsonl").read_text().splitlines())
    }
    results = []
    for case in CASES:
        matches = [
            p
            for p in resolver.parents.values()
            if p["source"] == SOURCE
            and _pages(p) == case["pages"]
            and all(phrase.casefold() in p["text"].casefold() for phrase in case["required"])
        ]
        if len(matches) != 1:
            raise ImportProblem("real_example_parent_missing_or_ambiguous:" + case["id"])
        parent = matches[0]
        children = [
            resolver.children[i] for i in parent["child_ids"] if resolver.children[i]["eligible"]
        ]
        hits = [c for c in children if case["child_needle"].casefold() in c["body_text"].casefold()]
        if not hits or topics[parent["topic_id"]]["boundary_state"] != "confirmed":
            raise ImportProblem("real_example_unconfirmed_or_child_missing:" + case["id"])
        selected = hits[0]
        if case["id"] == "sentinel" and len(selected["body_text"].splitlines()) != 10:
            raise ImportProblem("real_example_code_line_layout_missing")
        hit = {"child_id": selected["id"], "snapshot_id": resolver.snapshot_id}
        resolved = resolver.resolve_parents([hit, hit], resolver.snapshot_id)
        if resolved["context"] != parent["text"] or len(resolved["parents"]) != 1:
            raise ImportProblem("real_example_resolution_failed")
        limited = resolver.resolve_parents([hit], resolver.snapshot_id, parent["token_count"] - 1)
        if limited["parents"] or limited["skipped"][0]["reason"] != "context_budget":
            raise ImportProblem("real_example_budget_failed")
        expected_units = {
            u["id"]
            for u in units.values()
            if u["source"] == SOURCE
            and u["page"] in case["pages"]
            and u["quality"] == "usable"
            and u["kind"] not in {"title", "heading"}
            and u["text"].strip()
        }
        if not expected_units <= set(parent["unit_ids"]):
            raise ImportProblem("real_example_body_coverage_gap:" + case["id"])
        results.append(
            {
                **case,
                "parent": parent,
                "children": children,
                "selected_child": selected,
                "continuation_links": topics[parent["topic_id"]].get("continuation_links", []),
                "retrieval": {
                    "child_pages": _pages(selected),
                    "returned_pages": _pages(parent),
                    "returned_parents": len(resolved["parents"]),
                    "duplicates_deduplicated": True,
                    "budget_rejected_without_truncation": True,
                },
                "passed": True,
            }
        )
    return {
        "snapshot_id": resolver.snapshot_id,
        "source": SOURCE,
        "cases": results,
        "passed": len(results),
        "semantic_search_evaluated": False,
    }


def build_comparison(bundle: Path, original_pages: Path, output: Path):
    if output.resolve().is_relative_to(bundle.resolve()):
        raise ImportProblem("comparison_output_must_be_outside_bundle")
    result = verify_examples(bundle)
    output.mkdir(parents=True, exist_ok=True)
    atomic_json(output / "comparison.json", result)
    esc = html.escape

    def pre(value):
        return "<pre>" + esc(value.replace("\uf07d", "•")) + "</pre>"

    sections = []
    for case in result["cases"]:
        parent, selected = case["parent"], case["selected_child"]
        originals = []
        for number, role in zip(case["pages"], case["roles"]):
            image = original_pages / f"lab03-p{number:02}.png"
            data = base64.b64encode(image.read_bytes()).decode()
            originals.append(
                f'<figure><figcaption>第 {number} 页 · {esc(role)}</figcaption><img onclick="showPage(this)" src="data:image/png;base64,{data}" alt="课件原页 {number}"></figure>'
            )
        child_cards = []
        for index, child in enumerate(case["children"], 1):
            chosen = child["id"] == selected["id"]
            child_cards.append(
                f'<details class="child {"selected" if chosen else ""}" {"open" if chosen else ""}><summary>子块 {index} · 第 {", ".join(map(str, _pages(child)))} 页 · {child["token_count"]} tokens {" · 本次命中" if chosen else ""}</summary>{pre(child["body_text"])}<small>{esc(child["id"])}</small></details>'
            )
        gaps = [g for g in parent.get("gaps", []) if g.get("quality") not in {"excluded"}]
        gap_note = (
            f"另保留 {len(gaps)} 条来源缺口标记（详见数据），不会用占位符伪装正文。"
            if gaps
            else "该父块没有待补正文标记。"
        )
        sections.append(f'''<section id="{case["id"]}"><div class="section-head"><span class="pass">实料验收通过</span><h2>{esc(case["name"])}</h2><p>{esc(case["reason"])}</p></div>
<div class="proof"><b>给定命中：</b>第 {", ".join(map(str, _pages(selected)))} 页的一个子块 <span>→</span> 回取第 {", ".join(map(str, case["pages"]))} 页完整父块；重复命中只返回一次，预算不够时整块跳过。</div>
<div class="columns"><div><h3>① 原页 <small>点击图片放大</small></h3>{"".join(originals)}</div>
<div><h3>② 一个完整主题父块</h3><div class="meta">{parent["token_count"]} tokens · {len(case["children"])} 个可用子块 · 页 {", ".join(map(str, case["pages"]))}</div>{pre(parent["text"])}<p class="note">{gap_note}</p><details><summary>来源与续接证据</summary>{pre(json.dumps(case["continuation_links"], ensure_ascii=False, indent=2))}</details></div>
<div><h3>③ 检索子块</h3><p class="note">下面是真实子块正文。这里只验证给定子块ID能回取正确父块，没有调用语义检索。</p>{"".join(child_cards)}</div></div></section>''')
    page = (
        """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>真实课件 · 跨页父子切片对照</title><style>
*{box-sizing:border-box}body{margin:0;background:#f5f7fb;color:#182536;font:16px/1.65 system-ui,-apple-system,"PingFang SC",sans-serif}header,main{max-width:1700px;margin:auto;padding:32px}header{padding-bottom:10px}h1{font-size:30px;margin:0 0 12px}h2{font-size:23px;margin:8px 0}h3{font-size:17px;margin:0 0 16px;color:#165b75}p{margin:8px 0}nav{display:flex;gap:12px;flex-wrap:wrap;margin:22px 0}nav a{padding:10px 18px;background:white;border:1px solid #dce5ee;border-radius:8px;text-decoration:none;color:#165b75}.columns{display:grid;grid-template-columns:1.15fr 1fr .85fr;gap:24px}.columns>div{min-width:0;background:white;padding:20px;border:1px solid #dce5ee;border-radius:12px}section{margin-bottom:64px;scroll-margin-top:20px}.section-head p{max-width:1000px;color:#4d5d70}.pass{color:#176b4c;background:#e1f3eb;padding:4px 10px;border-radius:5px;font-size:13px}.proof{padding:14px 18px;margin:18px 0;background:#e7f2fc;border-left:4px solid #2779af;border-radius:5px}.proof span{margin:0 12px}figure{margin:0 0 24px}figcaption{font-weight:600;font-size:14px;margin-bottom:8px}img{width:100%;display:block;border:1px solid #e3e8ed;cursor:zoom-in}pre{font:13px/1.8 ui-monospace,SFMono-Regular,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere;margin:12px 0;color:#253347}.meta,.note,small{color:#66768a;font-size:12px}.meta{padding-bottom:10px;border-bottom:1px solid #e5eaf0}.child{padding:13px;margin:12px 0;border:1px solid #dce5ee;border-radius:7px}.child.selected{border:2px solid #2779af;background:#f4f9ff}summary{cursor:pointer;font-size:14px;font-weight:600}.child small{font-size:10px;overflow-wrap:anywhere}dialog{border:0;padding:12px;max-width:95vw;max-height:95vh;border-radius:12px}dialog::backdrop{background:#0009}dialog img{max-height:85vh;width:auto;max-width:90vw;object-fit:contain}button{font:inherit;background:#edf2f7;border:0;border-radius:5px;padding:5px 15px;cursor:pointer;margin-bottom:8px}@media(max-width:1000px){.columns{grid-template-columns:1fr}header,main{padding:20px}}@media print{nav{display:none}.columns{grid-template-columns:1fr 1fr}.columns>div:last-child{grid-column:span 2}section{break-before:page}details{display:block}}
</style><header><p class="note">AI-teaching-agent · 真实材料验收</p><h1>原页 → 跨页父块 → 检索子块</h1><p>先验证三组真实教学主题，再应用同一规则处理全量。正文保留原提取；图片补充明确绑定原图。没有逐页人工审核任务。</p><nav>"""
        + "".join(
            f'<a href="#{c["id"]}">第 {", ".join(map(str, c["pages"]))} 页 · {esc(c["name"].split("：")[0])}</a>'
            for c in CASES
        )
        + "</nav></header><main>"
        + "".join(sections)
        + '<p class="note">版本 '
        + esc(result["snapshot_id"])
        + '。页图来自原PDF；本报告不修改解析和审核记录。</p></main><dialog id="pageView"><button onclick="this.parentElement.close()">关闭原页</button><img id="zoomed" alt="放大的课件原页"></dialog><script>function showPage(img){document.getElementById("zoomed").src=img.src;document.getElementById("pageView").showModal()}</script></html>'
    )
    atomic_text(output / "comparison.html", page)
    atomic_text(
        output / "comparison.md",
        "# 真实跨页父子切片对照\n\n"
        + "\n".join(
            f"- 第 {', '.join(map(str, c['pages']))} 页 → 一个 {c['parent']['token_count']} tokens 父块 → {len(c['children'])} 个可用子块；命中第 {', '.join(map(str, _pages(c['selected_child'])))} 页子块可回取全部页面。"
            for c in result["cases"]
        )
        + "\n\n完整原页、父块和子块正文见 comparison.html；验证数据见 comparison.json。\n",
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--original-pages", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = build_comparison(args.bundle, args.original_pages, args.output)
    print(
        json.dumps(
            {
                "passed": result["passed"],
                "snapshot_id": result["snapshot_id"],
                "examples": [
                    {
                        "pages": c["pages"],
                        "parent_id": c["parent"]["id"],
                        "children": len(c["children"]),
                    }
                    for c in result["cases"]
                ],
            }
        )
    )


if __name__ == "__main__":
    main()
