import unittest

from app.services.coursework_presentation import (
    answer_formats,
    editor_html,
    feedback_html,
    question_html,
)


class CourseworkPresentationTest(unittest.TestCase):
    def test_question_escapes_public_content_and_omits_private_material(self):
        problem = {
            "title": "<img src=x>",
            "prompt": "x && y",
            "support_code": "secret",
            "hidden_tests": [{"expected": "secret"}],
            "public_tests": [{"testcode": "f(n < 3);", "expected": "</pre><script>"}],
        }
        html = question_html(problem, "en")
        assert "<img" not in html and "<script>" not in html and "secret" not in html
        assert "&lt;img" in html and "x &amp;&amp; y" in html and "n &lt; 3" in html
        assert ">Test</th>" in html and ">Result</th>" in html and ">Input</th>" not in html
        problem["public_tests"].append({"stdin": "3", "expected": "1"})
        assert ">输入</th>" in question_html(problem, "zh")

    def test_editor_fragment_and_form_formats(self):
        problem = {
            "id": 5,
            "language": "java",
            "answer_kind": "method",
            "starter_code": "</textarea><img>",
        }
        html = editor_html(problem, "en")
        assert html.count("</textarea>") == 1 and "&lt;img&gt;" in html
        assert "method declaration" in html and 'aria-label="Java code"' in html
        assert [row["kind"] for row in answer_formats("en")["python"]] == ["program"]

    def test_feedback_distinguishes_withheld_from_empty(self):
        html = feedback_html(
            [
                {"status": "failed", "expected": "<script>", "actual": "", "testcode": "f()"},
                {"status": "passed"},
            ],
            "en",
        )
        assert ">Test</th>" in html and ">Input</th>" not in html
        assert "Withheld" in html and "<pre></pre>" in html and "&lt;script&gt;" in html
        assert "<script>" not in html and "Passed" in html
        assert feedback_html([], "zh") == ""
        hint = feedback_html([{"first_difference_line": 3, "status": "failed"}], "en")
        assert "First differing line" in hint and "<pre>3</pre>" in hint
