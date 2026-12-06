"""Exercise publication, visibility, chat reuse and durable attempts with isolated data."""

import asyncio
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import coursework as api
from app.api.dependencies import require_current_user
from app.api.errors import APIError, install_error_handlers
from app.models.coursework import CourseworkCourse, CourseworkMember
from app.services.python_sandbox import SandboxQueue
from app.services.assignments import assignment_chat_context, recover_pending_attempts


class CourseworkTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(engine.dispose)
        # These two existing production tables use MySQL-specific types.
        with engine.begin() as db:
            db.exec_driver_sql("CREATE TABLE users(user_id INTEGER PRIMARY KEY, display_name TEXT, email TEXT, status TEXT DEFAULT 'ACTIVE')")
            db.exec_driver_sql(
                "CREATE TABLE chat_sessions(chat_session_id INTEGER PRIMARY KEY, "
                "user_id INT, title TEXT, title_is_manual BOOL, created_at DATETIME, "
                "updated_at DATETIME, last_activity_at DATETIME)"
            )
            db.exec_driver_sql(
                "INSERT INTO users(user_id, display_name) VALUES (1,'teacher'),(2,'student'),(3,'other'),(4,'staff')"
            )
            for table in CourseworkCourse.metadata.sorted_tables:
                if table.name.startswith("coursework_"):
                    table.create(db)
        self.factory = sessionmaker(engine)
        self.request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    runtime=SimpleNamespace(session_factory=self.factory), account_limiter=Mock(), sandbox_queue=SandboxQueue()
                )
            )
        )
        self.owner, self.student, self.other, self.staff = (
            SimpleNamespace(user_id=str(i)) for i in range(1, 5)
        )
        with self.factory.begin() as db:
            db.add(CourseworkCourse(id=1, title="Python"))
            db.add_all(
                CourseworkMember(course_id=1, user_id=i, role=role, group=group)
                for i, role, group in [
                    (1, "teacher", None),
                    (2, "student", "A"),
                    (3, "student", "B"),
                    (4, "teacher", None),
                ]
            )
        self.spec = api.Publication(
            title="Exercise",
            groups=["A"],
            problems=[
                api.ProblemBody(
                    title="Echo",
                    prompt="Echo the line.",
                    reference_code="private-reference",
                    public_tests=[api.Case(stdin="sample", expected="sample")],
                    hidden_tests=[api.Case(stdin="secret-input", expected="secret-output")],
                )
            ],
        )
        self.aid = api.publish(1, self.spec, self.request, self.owner)["id"]
        self.pid = api.details(self.aid, self.request, self.student)["problems"][0]["id"]

    def test_chat_java_example_uses_only_visible_prechecks(self):
        request = Mock()
        request.app.state.sandbox_queue = SandboxQueue()
        request.app.state.runtime.session_factory = MagicMock()
        db = request.app.state.runtime.session_factory.return_value.__enter__.return_value
        db.scalar.return_value = SimpleNamespace(assignment_id=3, problem_id=4)
        cases = [
            {"stdin": "", "testcode": "print(a);", "expected": "value"},
            {"precheck": False}, {"show_result": False},
        ]
        problem = SimpleNamespace(language="java", answer_kind="class", support_code="class Helper {}",
                                  public_tests=cases)
        with patch("app.api.coursework.student_problem", return_value=problem), patch(
            "app.api.coursework.evaluate", new=AsyncMock(return_value={"status": "passed"})
        ) as grade:
            def run_example(index):
                return asyncio.run(api.execute_chat_example(
                    request, SimpleNamespace(user_id=123), 7, "class A {}", "ignored", language="java", example=index
                ))
            self.assertEqual(run_example(1), {"status": "passed"})
            for index in (0, 2, 3, 4):
                with self.assertRaises(APIError):
                    run_example(index)
            db.scalar.return_value = None
            with self.assertRaises(APIError):
                run_example(1)
            grade.assert_awaited_once_with("class A {}", cases[0], "java", "class",
                                           "class Helper {}", example=True)

    def test_teacher_creates_course_and_enrolls_by_email(self):
        with self.factory.begin() as db:
            db.execute(api.User.__table__.update().where(api.User.user_id == 2).values(email="learner@example.com"))
        body = api.NewCourse(title="  New course  ")
        with self.assertRaises(APIError):
            api.create_course(body, self.request, self.student)
        course = api.create_course(body, self.request, self.owner)
        self.assertEqual(course["title"], "New course")
        cid = course["id"]
        enrollment = api.Enrollment(email=" Learner@Example.com ")
        for outsider in (self.student, self.staff):
            with self.assertRaises(APIError):
                api.enroll_student(cid, enrollment, self.request, outsider)
        with self.assertRaises(APIError):
            api.enroll_student(cid, api.Enrollment(email="absent@example.com"), self.request, self.owner)
        for _ in range(2):
            api.enroll_student(cid, enrollment, self.request, self.owner)
        self.assertEqual(len(api.roster(cid, self.request, self.owner)["students"]), 1)
        self.assertIn(cid, [c["id"] for c in api.courses(self.request, self.student)["courses"]])
        assigned = api.publish(cid, self.spec.model_copy(update={"groups": [], "student_ids": [2]}), self.request, self.owner)
        self.assertEqual(api.assignments(cid, self.request, self.student)["assignments"], [assigned])

    def test_http_view_language_is_single_and_endpoint_scoped(self):
        app = FastAPI()
        app.include_router(api.router)
        install_error_handlers(app)
        app.state.http_settings = SimpleNamespace(require_trusted_proxy=False, allowed_origins=["http://testserver"])
        app.state.runtime = self.request.app.state.runtime
        app.state.account_limiter = self.request.app.state.account_limiter
        app.state.sandbox_queue = self.request.app.state.sandbox_queue
        app.dependency_overrides[require_current_user] = lambda: self.owner
        base = "/api/v1/coursework"
        roster = base + "/courses/1/roster"
        with TestClient(app) as client:
            english = client.get(roster + "?view_language=en")
            self.assertEqual(english.status_code, 200, english.text)
            self.assertEqual(english.json()["answer_formats"]["java"][0]["label"], "Complete program")
            self.assertEqual(client.get(roster + "?view_language=zh").status_code, 200)
            for invalid in ("view_language=en&view_language=zh", "other=1", "view_language=fr"):
                self.assertEqual(client.get(roster + "?" + invalid).status_code, 422)
            self.assertEqual(client.get(base + "/courses?view_language=zh").status_code, 422)
            app.dependency_overrides[require_current_user] = lambda: self.student
            path = f"{base}/assignments/{self.aid}/problems/{self.pid}"
            result = SimpleNamespace(stdout="sample", stderr="", timed_out=False, exit_code=0)
            with patch.object(api, "execute_python", new=AsyncMock(return_value=result)):
                for action in ("run", "submit"):
                    response = client.post(path + "/" + action + "?view_language=en",
                                           json={"code": "print(1)"}, headers={"Origin": "http://testserver"})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIn("Test results", response.json()["feedback_html"])

    def test_publication_scope_and_teacher_reference(self):
        for actor in (self.other, self.staff):
            self.assertEqual(api.assignments(1, self.request, actor), {"assignments": []})
            with self.assertRaises(APIError):
                api.details(self.aid, self.request, actor)
        with self.assertRaises(APIError):
            api.gradebook(self.aid, self.request, self.student)
        with self.assertRaises(APIError):
            api.publish(1, self.spec, self.request, self.student)
        with self.assertRaises(APIError):
            api.publish(
                1, self.spec.model_copy(update={"student_ids": [99]}), self.request, self.owner
            )
        problem = api.details(self.aid, self.request, self.student)["problems"][0]
        self.assertEqual(problem["answer_kind"], "program")
        self.assertNotIn("support_code", problem)
        self.assertNotIn("private-reference", str(problem))
        self.assertNotIn("secret-input", str(problem))
        teacher = api.details(self.aid, self.request, self.owner)["problems"][0]
        self.assertEqual(teacher["reference_code"], "private-reference")
        self.assertNotIn("secret-input", teacher["question_html"])
        with self.factory() as db:
            private = db.get(api.Problem, self.pid)
            self.assertEqual(private.reference_code, "private-reference")
            self.assertEqual(
                private.hidden_tests, [{"stdin": "secret-input", "expected": "secret-output",
                                        "testcode": "", "precheck": False, "show_result": False}]
            )

    def test_two_recipients_have_separate_history_and_chat(self):
        publication = self.spec.model_copy(update={"groups": [], "student_ids": [2, 3]})
        aid = api.publish(1, publication, self.request, self.owner)["id"]
        pid = api.details(aid, self.request, self.other)["problems"][0]["id"]
        attempt, _, language, _, _ = api.start_attempt(self.factory, aid, pid, 2, "my private work", "submit")
        self.assertEqual(language, "python")
        api.finish_attempt(self.factory, attempt, [], [], "error")
        self.assertEqual(api.history(aid, pid, self.request, self.other)["submissions"], [])
        with self.assertRaises(APIError):
            api.history(aid, self.pid, self.request, self.student)
        first = api.chat(aid, pid, api.Draft(code="draft A"), self.request, self.student)
        second = api.chat(aid, pid, api.Draft(code="draft B"), self.request, self.other)
        self.assertNotEqual(first, second)
        with self.factory() as db:
            self.assertIsNone(assignment_chat_context(db, 2, int(second["session_id"])))
            context = assignment_chat_context(db, 2, int(first["session_id"]))
            self.assertEqual(context["assignment_title"], "Exercise")
            self.assertEqual(context["course_title"], "Python")

    def grade(self, action, code, results):
        with patch.object(api, "execute_python", new=AsyncMock(side_effect=results)):
            return asyncio.run(
                action(self.aid, self.pid, api.Answer(code=code), self.request, self.student)
            )

    def test_fourth_submission_waits_for_all_cases_and_chat_uses_same_slots(self):
        async def exercise():
            entered = asyncio.Queue()
            release = {str(n): asyncio.Event() for n in range(4)}

            async def runner(code, stdin, **kwargs):
                await entered.put((code, stdin))
                if stdin == "secret-input":
                    await release[code].wait()
                return SimpleNamespace(stdout=stdin, stderr="", exit_code=0, timed_out=False)

            async def submit(n):
                answer = api.Answer(code=str(n), request_key=f"00000000-0000-4000-8000-{n:012x}")
                return await api.submit(self.aid, self.pid, answer, self.request, self.student)

            jobs = []
            with patch.object(api, "execute_python", side_effect=runner):
                try:
                    for n in range(3):
                        jobs.append(asyncio.create_task(submit(n)))
                        for _ in range(2):
                            code, _stdin = await asyncio.wait_for(entered.get(), 2)
                            self.assertEqual(code, str(n))
                    jobs.append(asyncio.create_task(submit(3)))
                    await asyncio.sleep(0)
                    state = await api.queue_status("00000000-0000-4000-8000-000000000003", self.request, self.student)
                    self.assertEqual(state["status"], "queued")
                    jobs.append(asyncio.create_task(api.execute_chat_example(
                        self.request, self.student, 7, "chat", "input")))
                    await asyncio.sleep(0)
                    self.assertTrue(entered.empty())
                    release["0"].set()
                    self.assertEqual((await asyncio.wait_for(entered.get(), 2))[0], "3")
                    self.assertEqual((await asyncio.wait_for(entered.get(), 2))[0], "3")
                    release["3"].set()
                    self.assertEqual((await asyncio.wait_for(entered.get(), 2))[0], "chat")
                    for n in (1, 2):
                        release[str(n)].set()
                        await jobs[n]
                finally:
                    for event in release.values():
                        event.set()
                    await asyncio.gather(*jobs, return_exceptions=True)
                for job in jobs:
                    job.result()
        asyncio.run(exercise())

    def test_cancelled_waiters_leave_the_queue_and_status_is_private(self):
        async def exercise():
            queue = self.request.app.state.sandbox_queue
            key = "5c33a898-8729-4dd2-a620-602032762f8d"
            async def wait():
                async with queue.slot((2, key)):
                    self.fail("a cancelled job should never run")
            async with queue.slot(), queue.slot(), queue.slot():
                task = asyncio.create_task(wait())
                await asyncio.sleep(0)
                async def status(user):
                    return (await api.queue_status(key, self.request, user))["status"]
                self.assertEqual(await status(self.student), "queued")
                self.assertEqual(await status(self.other), "inactive")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(await status(self.student), "inactive")
            async with queue.slot((2, key)):
                self.assertEqual(await status(self.student), "running")
        asyncio.run(exercise())

    def test_attempt_history_chat_and_private_outputs(self):
        ok = SimpleNamespace(stdout="sample\n", stderr="", exit_code=0, timed_out=False)
        timeout = SimpleNamespace(stdout="secret-input", stderr="", exit_code=None, timed_out=True)
        wrong = SimpleNamespace(stdout="oops", stderr="", exit_code=0, timed_out=False)
        error = SimpleNamespace(stdout="", stderr="exception", exit_code=1, timed_out=False)
        self.assertEqual(
            self.grade(api.run, "code1", [wrong])["public_results"][0]["status"], "failed"
        )
        first = self.grade(api.submit, "code2", [ok, timeout])
        self.assertEqual((first["passed"], first["total"]), (1, 2))
        self.assertNotIn("secret-input", json.dumps(first))
        second = self.grade(api.submit, "code3", [error, timeout])
        self.assertEqual(second["public_results"][0]["status"], "runtime_error")
        self.assertEqual(
            self.grade(api.run, "code4", [timeout])["public_results"][0]["status"], "timeout"
        )
        records = api.history(self.aid, self.pid, self.request, self.student)["submissions"]
        self.assertEqual([r["code"] for r in records], ["code3", "code2"])
        book = api.gradebook(self.aid, self.request, self.owner)["students"]
        self.assertEqual([s["id"] for s in book], [2])
        self.assertEqual(book[0]["submissions"], records)
        for other in (self.other, self.staff, self.owner):
            with self.assertRaises(APIError):
                api.history(self.aid, self.pid, self.request, other)

        def open_chat(code):
            return api.chat(self.aid, self.pid, api.Draft(code=code), self.request, self.student)

        sid = int(open_chat("one")["session_id"])
        self.assertEqual(int(open_chat("updated")["session_id"]), sid)
        with self.factory() as db:
            ctx = assignment_chat_context(db, 2, sid)
            self.assertEqual(ctx["code"], "updated")
            self.assertFalse(ctx["visible_result"]["matches_draft"])
            self.assertNotIn("private-reference", str(ctx))
            self.assertNotIn("hidden_results", str(ctx))
            self.assertIsNone(assignment_chat_context(db, 3, sid))
            self.assertIn(
                "secret-input",
                str(
                    db.scalar(
                        select(api.Attempt).where(api.Attempt.id == first["id"])
                    ).hidden_results
                ),
            )

    def test_java_grader_reports_compile_errors_and_uses_the_saved_language(self):
        problem = self.spec.problems[0].model_copy(update={"language": "java"})
        java = api.publish(1, self.spec.model_copy(update={"problems": [problem]}), self.request, self.owner)
        pid = api.details(java["id"], self.request, self.student)["problems"][0]["id"]
        error = SimpleNamespace(stdout="", stderr="Main.java:3: error", exit_code=65, timed_out=False, compile_error=True)
        with patch.object(api, "execute_java", new=AsyncMock(return_value=error)) as runner:
            result = asyncio.run(api.run(java["id"], pid, api.Answer(code="class Main {}"), self.request, self.student))
        runner.assert_awaited_once_with("class Main {}", "sample")
        self.assertEqual(result["public_results"][0]["status"], "compile_error")
        self.assertIn("Main.java:3", result["public_results"][0]["stderr"])

    def test_service_outage_and_restart_are_recorded_as_errors(self):
        with self.assertRaises(APIError):
            self.grade(api.submit, "code", [APIError(503, "SANDBOX_UNAVAILABLE", "unavailable")])
        api.start_attempt(self.factory, self.aid, self.pid, 2, "interrupted", "submit")
        recover_pending_attempts(self.factory)
        rows = api.history(self.aid, self.pid, self.request, self.student)["submissions"]
        self.assertEqual([r["status"] for r in rows], ["error", "error"])

    def test_case_flags_and_private_support(self):
        payload = dict(
            language="java", answer_kind="method", title="Sum", prompt="Sum",
            support_code="class PrivateHelper {}", reference_code="int count(){return 1;}",
            public_tests=[
                dict(expected="1", testcode="System.out.println(count());", precheck=False),
                dict(expected="1", testcode="System.out.println(1);", show_result=False),
            ],
            hidden_tests=[dict(expected="hidden", testcode="System.out.println(123);",
                               precheck=True, show_result=True)],
        )
        p = api.ProblemBody(**payload)
        aid = api.publish(1, self.spec.model_copy(update={"problems": [p]}), self.request, self.owner)["id"]
        detail = api.details(aid, self.request, self.student)["problems"][0]
        pid = detail["id"]
        self.assertNotIn("PrivateHelper", str(detail))
        self.assertNotIn("println(123)", str(detail))
        outcome = SimpleNamespace(stdout="1", stderr="PrivateHelper", exit_code=0, timed_out=False, compile_error=False)
        with patch.object(api, "execute_java", new=AsyncMock(return_value=outcome)) as runner:
            for action, totals in [(api.run, (1, 2)), (api.submit, (2, 3))]:
                report = asyncio.run(action(aid, pid, api.Answer(code=p.reference_code), self.request, self.student))
                self.assertEqual((report["passed"], report["total"]), totals)
                self.assertEqual(report["public_results"][-1], {"status": "failed"})
                self.assertNotIn("PrivateHelper", str(report))
                self.assertNotIn("hidden", str(report))
            self.assertEqual(runner.await_count, 5)
            self.assertEqual(report["public_results"][0]["actual"], "1")
            self.assertIn(p.support_code, runner.await_args_list[0].args[0])
            self.assertNotIn("println(123)", runner.await_args_list[0].args[0])
            outcome.stdout = "1\r\nPrivateHelper"
            report = asyncio.run(api.submit(aid, pid, api.Answer(code=p.reference_code), self.request, self.student))
            mismatch = report["public_results"][0]
            self.assertEqual(mismatch["first_difference_line"], 2)
            self.assertNotIn("actual", mismatch)
            self.assertNotIn("PrivateHelper", str(report))
        sid = api.chat(aid, pid, api.Draft(code="draft"), self.request, self.student)["session_id"]
        with self.factory() as db:
            context = assignment_chat_context(db, 2, int(sid))
            self.assertEqual(context["answer_kind"], "method")
            self.assertEqual(context["visible_result"]["public_results"][0]["first_difference_line"], 2)
            self.assertNotIn("PrivateHelper", str(context))
            self.assertNotIn("println(123)", str(context))
        for changes in ({"language": "python"}, {"answer_kind": "program"}, {"reference_code": "x"*12000},
                        {"hidden_tests": [{"expected": ""}]}):
            with self.assertRaises(ValueError):
                api.ProblemBody(**{**payload, **changes})

    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "JDK is required")
    def test_java_fragment_compilation(self):
        support = "import java.util.stream.Stream; public interface Helper { int value(); }"
        cases = [
            ("method", "public int value(){ return Arrays.asList(1,2,3).size(); }", "System.out.print(value());"),
            ("class", 'public enum Choice implements Helper { ONE; public int value(){ return 3; }}',
             "System.out.print(Choice.ONE.value());"),
            ("class", '/* public { import foo; */ public class Foo { String s = \"public } import x;\"; }',
             'System.out.print(Stream.of(new Foo(), 2, 3).count());'),
        ]
        for kind, answer, testcode in cases:
            with self.subTest(kind=kind, answer=answer), tempfile.TemporaryDirectory() as job:
                Path(job, "Main.java").write_text(api.assemble_java(answer, kind, support, testcode), encoding="utf8")
                subprocess.run(["javac", "--release", "17", "Main.java"], cwd=job, check=True, timeout=15)
                ran = subprocess.run(["java", "-cp", ".", "Main"], cwd=job, check=True, timeout=10, capture_output=True)
                self.assertEqual(ran.stdout, b"3")
