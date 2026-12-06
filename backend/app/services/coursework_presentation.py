"""Render student-visible assignment content for the coursework panel."""

from html import escape


def question_html(problem, view_language):
    """Only public fields enter markup, always as escaped text nodes."""
    chinese = view_language == "zh"
    examples = problem["public_tests"]
    prompt = f'<h3>{escape(problem["title"])}</h3><p class="course-prompt">{escape(problem["prompt"])}</p>'
    if not examples:
        return prompt
    columns = []
    if any(case.get("testcode") for case in examples):
        columns.append(("testcode", "测试" if chinese else "Test"))
    if any(case.get("stdin") for case in examples) or not columns:
        columns.append(("stdin", "输入" if chinese else "Input"))
    columns.append(("expected", "结果" if chinese else "Result"))
    headers = "".join(f'<th scope="col">{label}</th>' for _, label in columns)
    rows = []
    for case in examples:
        cells = "".join(f"<td><pre>{escape(case.get(key, ''))}</pre></td>" for key, _ in columns)
        rows.append(f"<tr>{cells}</tr>")
    caption = "公开用例" if chinese else "Public examples"
    return (
        f'{prompt}<div class="course-examples-scroll"><table class="course-examples-table">'
        f"<caption>{caption}</caption><thead><tr>{headers}</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


_FORMATS = {
    "program": (
        "完整程序",
        "Complete program",
        "填写完整的可运行程序。",
        "Enter the complete runnable program.",
    ),
    "method": (
        "方法",
        "Method",
        "填写完整的方法声明和方法体，可包含辅助方法。",
        "Enter the method declaration and body, including any helper methods.",
    ),
    "class": (
        "类或枚举",
        "Class or enum",
        "填写完整的类或枚举声明。",
        "Enter the complete class or enum declaration.",
    ),
}


def answer_formats(view_language):
    offset = int(view_language == "en")
    return {
        language: [
            {"kind": kind, "label": _FORMATS[kind][offset], "hint": _FORMATS[kind][2 + offset]}
            for kind in kinds
        ]
        for language, kinds in {
            "java": ("program", "method", "class"),
            "python": ("program",),
        }.items()
    }


def editor_html(problem, view_language):
    language = "Java" if problem["language"] == "java" else "Python"
    chinese = view_language == "zh"
    label = f"{language} 代码" if chinese else f"{language} code"
    hint = _FORMATS[problem.get("answer_kind") or "program"][2 if chinese else 3]
    hint_id = f"course-answer-hint-{int(problem['id'])}"
    return (
        f'<label class="course-editor">{label}<span class="course-answer-hint" id="{hint_id}">{hint}</span>'
        f'<textarea aria-label="{label}" aria-describedby="{hint_id}" maxlength="12000" rows="10" '
        f'spellcheck="false">{escape(problem["starter_code"])}</textarea></label>'
    )


_STATUS = {
    "passed": ("通过", "Passed"),
    "failed": ("未通过", "Failed"),
    "compile_error": ("编译错误", "Compilation error"),
    "timeout": ("运行超时", "Timed out"),
    "runtime_error": ("运行出错", "Runtime error"),
    "error": ("判题服务出错", "Grading error"),
}


def feedback_html(public_results, view_language):
    if not public_results:
        return ""
    index = int(view_language == "en")
    columns = [
        (key, names[index])
        for key, names, include in (
            ("testcode", ("测试", "Test"), any(r.get("testcode") for r in public_results)),
            ("stdin", ("输入", "Input"), any(r.get("stdin") for r in public_results)),
            ("expected", ("预期输出", "Expected"), any("expected" in r for r in public_results)),
            ("actual", ("实际输出", "Actual"), any("actual" in r for r in public_results)),
            (
                "first_difference_line",
                ("首次差异行", "First differing line"),
                any("first_difference_line" in r for r in public_results),
            ),
            (
                "stderr",
                ("错误输出", "Standard error"),
                any(r.get("stderr") for r in public_results),
            ),
        )
        if include
    ]
    withheld = ("未公开", "Withheld")[index]
    rows = []
    for number, case in enumerate(public_results, start=1):
        cells = []
        for key, _ in columns:
            missing = "—" if key == "first_difference_line" else withheld
            content = (
                f"<pre>{escape(str(case[key]))}</pre>" if key in case else f"<span>{missing}</span>"
            )
            cells.append(f"<td>{content}</td>")
        status = case["status"]
        label = escape(_STATUS.get(status, (status, status))[index])
        rows.append(f'<tr><th scope="row">{number}</th>{"".join(cells)}<td>{label}</td></tr>')
    caption = ("测试结果", "Test results")[index]
    status_header = ("状态", "Status")[index]
    headers = "".join(f'<th scope="col">{label}</th>' for _, label in columns)
    return (
        '<div class="course-examples-scroll"><table class="course-examples-table">'
        f'<caption>{caption}</caption><thead><tr><th scope="col">#</th>{headers}'
        f'<th scope="col">{status_header}</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )
