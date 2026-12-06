"""Assemble one Java 17 compilation unit for one isolated coursework test."""

import re


# Match whole lexical tokens so that braces, modifiers and semicolons inside
# comments, literals and text blocks cannot alter compilation-unit assembly.
_TOKEN = re.compile(
    r'//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|"""(?:\\[\s\S]|"(?!"")|[^"\\])*?"""'
    r'|"(?:\\[\s\S]|[^"\\])*"|\'(?:\\[\s\S]|[^\'\\])*\'|[\w$]+|\s+|.',
    re.DOTALL,
)


def _parts(source, *, declarations):
    imports = []
    body = []
    depth = 0
    import_start = None
    for match in _TOKEN.finditer(source):
        token = match.group()
        if import_start is not None:
            if token == ";":
                imports.append(source[import_start:match.end()])
                import_start = None
            continue
        if not depth and token == "import":
            import_start = match.start()
            body.append("\n")
        elif not depth and token == "package":
            raise ValueError("作业代码应使用默认包，请移除 package 声明。")
        elif not depth and declarations and token == "public":
            body.append(" ")
        else:
            body.append(token)
            if token == "{":
                depth += 1
            elif token == "}":
                depth -= 1
    if import_start is not None:
        raise ValueError("import 声明需要以分号结尾。")
    return imports, "".join(body)


def assemble_java(code: str, answer_kind: str = "program", support_code: str = "", testcode: str = "") -> str:
    if answer_kind == "program":
        source = code
    elif answer_kind in {"method", "class"}:
        imports, answer = _parts(code, declarations=answer_kind == "class")
        helpers, support = _parts(support_code, declarations=True)
        top_level, methods = (answer, "") if answer_kind == "class" else ("", answer)
        source = "\n".join([
            "import java.util.*;", *imports, *helpers, support, top_level,
            "public class Main {", methods,
            "private void $courseworkTest() throws Throwable {", testcode, "}",
            "public static void main(String[] args) throws Throwable {",
            "new Main().$courseworkTest();", "}", "}",
        ])
    else:
        raise ValueError("未知的 Java 作答类型。")
    if len(source) > 12000:
        raise ValueError("生成的 Java 源码超过沙箱的 12000 字符限制。")
    return source
