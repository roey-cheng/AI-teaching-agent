"""Course-scoped Python assignments and their student submission histories."""

import asyncio
import json
from datetime import UTC, datetime
from itertools import zip_longest
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from sqlalchemy import select

from app.api.dependencies import CurrentUser
from app.api.errors import APIError
from app.api.security import ResourceRoute
from app.core.async_work import complete_before_cancelling, complete_in_thread
from app.models import ChatSession, User
from app.models.coursework import (
    CourseworkAssignment as Assignment,
)
from app.models.coursework import (
    CourseworkAttempt as Attempt,
)
from app.models.coursework import (
    CourseworkChat as Chat,
)
from app.models.coursework import (
    CourseworkCourse as Course,
)
from app.models.coursework import (
    CourseworkMember as Member,
)
from app.models.coursework import (
    CourseworkProblem as Problem,
)
from app.models.coursework import (
    CourseworkRecipient as Recipient,
)
from app.schemas._validation import normalize_email_input
from app.services.assignments import (
    assignment_access,
    attempt_view,
    case_view,
    member,
    missing,
    student_problem,
)
from app.services.python_sandbox import execute_java, execute_python
from app.services.java_coursework import assemble_java
from app.services.coursework_presentation import answer_formats, editor_html, feedback_html, question_html


class CourseworkRoute(ResourceRoute):
    max_body_bytes = 1024 * 1024
    allowed_query_names = frozenset({"view_language"})


router = APIRouter(prefix="/api/v1/coursework", route_class=CourseworkRoute)
problem_path = "/assignments/{aid}/problems/{pid}"


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NewCourse(Body):
    model_config = ConfigDict(str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=160)


class Enrollment(Body):
    email: EmailStr = Field(max_length=320)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value):
        return normalize_email_input(value)


class Case(Body):
    stdin: str = Field(default="", max_length=4000)
    expected: str = Field(max_length=4000)
    testcode: str = Field(default="", max_length=4000)
    precheck: bool = True
    show_result: bool = True


class ProblemBody(Body):
    language: Literal["python", "java"] = "python"
    answer_kind: Literal["program", "method", "class"] = "program"
    support_code: str = Field(default="", max_length=12000)
    title: str = Field(min_length=1, max_length=160)
    prompt: str = Field(min_length=1, max_length=12000)
    starter_code: str = Field(default="", max_length=12000)
    reference_code: str = Field(min_length=1, max_length=12000)
    public_tests: list[Case] = Field(max_length=10)
    hidden_tests: list[Case] = Field(max_length=10)

    @model_validator(mode="after")
    def validate_public_material_size(self):
        # Case defaults apply to examples. Explicit overrides on hidden tests
        # are preserved, including when a Case instance came from another list.
        self.hidden_tests = [
            case.model_copy(update={
                key: False for key in ("precheck", "show_result") if key not in case.model_fields_set
            })
            for case in self.hidden_tests
        ]
        cases = self.public_tests + self.hidden_tests
        if not cases:
            raise ValueError("每题至少需要一个测试。")
        if self.answer_kind != "program":
            if self.language != "java" or any(not case.testcode.strip() for case in cases):
                raise ValueError("Java 方法和类型题的每个测试均需填写测试代码。")
            for case in cases:
                assemble_java(self.reference_code, self.answer_kind, self.support_code, case.testcode)
        elif self.support_code or any(case.testcode for case in cases):
            raise ValueError("辅助代码和测试代码仅适用于 Java 方法或类型题。")
        public = [self.prompt, [test.model_dump() for test in self.public_tests]]
        if len(json.dumps(public, ensure_ascii=False).encode("utf8")) > 12000:
            raise ValueError("Public problem materials exceed the assignment context limit")
        return self


class Publication(Body):
    title: str = Field(min_length=1, max_length=160)
    problems: list[ProblemBody] = Field(min_length=1, max_length=20)
    student_ids: list[int] = Field(default_factory=list, max_length=2000)
    groups: list[str] = Field(default_factory=list, max_length=200)


class Draft(Body):
    code: str = Field(max_length=12000)


class Answer(Draft):
    request_key: str | None = Field(default=None, pattern=r"^[a-f0-9-]{36}$", max_length=36)
    code: str = Field(min_length=1, max_length=12000)


def now():
    return datetime.now(UTC).replace(tzinfo=None)


@router.get("/courses")
def courses(request: Request, user: CurrentUser):
    with request.app.state.runtime.session_factory() as db:
        rows = db.execute(
            select(Course, Member.role)
            .join(Member)
            .where(Member.user_id == int(user.user_id))
            .order_by(Course.id)
        )
        return {"courses": [{"id": c.id, "title": c.title, "role": role} for c, role in rows]}


@router.post("/courses")
def create_course(body: NewCourse, request: Request, user: CurrentUser):
    uid = int(user.user_id)
    with request.app.state.runtime.session_factory.begin() as db:
        teaching = select(Member.course_id).where(Member.user_id == uid, Member.role == "teacher")
        if db.scalar(teaching.limit(1)) is None:
            raise APIError(403, "COURSE_TEACHER_REQUIRED", "需要教师身份才能创建课程。")
        course = Course(title=body.title)
        db.add(course)
        db.flush()
        db.add(Member(course_id=course.id, user_id=uid, role="teacher"))
        return {"id": course.id, "title": course.title, "role": "teacher"}


def teacher(db, cid, uid):
    if member(db, cid, uid).role != "teacher":
        raise missing()


def roster_query(cid):
    return (
        select(Member, User.display_name)
        .join(User)
        .where(Member.course_id == cid, Member.role == "student")
        .order_by(Member.user_id)
    )


@router.get("/courses/{cid}/roster")
def roster(cid: int, request: Request, user: CurrentUser, view_language: Literal["zh", "en"] = "zh"):
    with request.app.state.runtime.session_factory() as db:
        teacher(db, cid, int(user.user_id))
        return {
            "answer_formats": answer_formats(view_language),
            "students": [
                {"id": m.user_id, "name": name, "group": m.group}
                for m, name in db.execute(roster_query(cid))
            ]
        }


@router.post("/courses/{cid}/roster")
def enroll_student(cid: int, body: Enrollment, request: Request, user: CurrentUser):
    with request.app.state.runtime.session_factory.begin() as db:
        # Serialize roster changes before the first consistent read, also on retry.
        db.scalar(select(Course.id).where(Course.id == cid).with_for_update())
        teacher(db, cid, int(user.user_id))
        student = db.execute(
            select(User.user_id, User.display_name)
            .where(User.email == body.email, User.status == "ACTIVE")
        ).one_or_none()
        if student is None:
            raise APIError(404, "STUDENT_ACCOUNT_NOT_FOUND", "未找到该邮箱对应的有效账号。")
        existing = db.get(Member, (cid, student.user_id))
        if existing is None:
            db.add(Member(course_id=cid, user_id=student.user_id, role="student"))
        elif existing.role != "student":
            raise APIError(409, "ALREADY_COURSE_TEACHER", "此账号已是这门课的教师。")
        return {"id": student.user_id, "name": student.display_name}


@router.get("/courses/{cid}/assignments")
def assignments(cid: int, request: Request, user: CurrentUser):
    uid = int(user.user_id)
    with request.app.state.runtime.session_factory() as db:
        enrollment = member(db, cid, uid)
        query = select(Assignment).where(Assignment.course_id == cid)
        if enrollment.role == "teacher":
            query = query.where(Assignment.teacher_id == uid)
        elif enrollment.role == "student":
            query = query.join(Recipient).where(Recipient.student_id == uid)
        else:
            raise missing()
        return {
            "assignments": [
                {"id": a.id, "title": a.title}
                for a in db.scalars(query.order_by(Assignment.id.desc()))
            ]
        }


@router.post("/courses/{cid}/assignments")
def publish(cid: int, body: Publication, request: Request, user: CurrentUser):
    uid = int(user.user_id)
    with request.app.state.runtime.session_factory.begin() as db:
        teacher(db, cid, uid)
        students = db.scalars(
            select(Member).where(Member.course_id == cid, Member.role == "student")
        ).all()
        ids, groups = set(body.student_ids), set(body.groups)
        if ids - {s.user_id for s in students} or groups - {s.group for s in students}:
            raise APIError(422, "INVALID_RECIPIENTS", "发布对象必须属于当前课程。")
        recipients = [
            s for s in students if not (ids or groups) or s.user_id in ids or s.group in groups
        ]
        if not recipients:
            raise APIError(422, "INVALID_RECIPIENTS", "所选范围没有学生。")
        assignment = Assignment(course_id=cid, teacher_id=uid, title=body.title)
        db.add(assignment)
        db.flush()
        db.add_all(Problem(assignment_id=assignment.id, **p.model_dump()) for p in body.problems)
        db.add_all(Recipient(assignment_id=assignment.id, student_id=s.user_id) for s in recipients)
        return {"id": assignment.id, "title": assignment.title}


@router.get("/assignments/{aid}")
def details(aid: int, request: Request, user: CurrentUser, view_language: Literal["zh", "en"] = "zh"):
    with request.app.state.runtime.session_factory() as db:
        assignment, role = assignment_access(db, aid, int(user.user_id))
        fields = [
                Problem.id,
                Problem.title,
                Problem.prompt,
                Problem.language,
                Problem.answer_kind,
                Problem.starter_code,
                Problem.public_tests,
        ]
        if role == "teacher":
            fields.extend([Problem.support_code, Problem.hidden_tests, Problem.reference_code])
        problems = db.execute(
            select(*fields)
            .where(Problem.assignment_id == aid)
            .order_by(Problem.id)
        ).mappings()
        result = []
        for row in problems:
            problem = dict(row)
            problem["public_tests"] = [case_view(case, True) for case in row["public_tests"]]
            public_fields = ("id", "title", "prompt", "language", "answer_kind", "public_tests", "starter_code")
            public_problem = {k: problem[k] for k in public_fields}
            problem["question_html"] = question_html(public_problem, view_language)
            problem["editor_html"] = editor_html(public_problem, view_language)
            if role == "teacher":
                problem["support_code"] = problem["support_code"] or ""
                problem["hidden_tests"] = [case_view(case, False) for case in row["hidden_tests"]]
            result.append(problem)
        return {
            "id": assignment.id,
            "title": assignment.title,
            "problems": result,
        }


def start_attempt(factory, aid, pid, uid, code, kind):
    with factory.begin() as db:
        problem = student_problem(db, aid, pid, uid)
        cases = [
            (case, example) for group, example in (
                (problem.public_tests, True), (problem.hidden_tests, False)
            )
            for case in group if kind == "submit" or case.get("precheck", example)
        ]
        if not cases:
            raise APIError(422, "NO_PRECHECK_CASES", "此题没有启用预检查的测试。")
        row = Attempt(
            problem_id=pid,
            student_id=uid,
            kind=kind,
            code=code,
            status="pending",
            passed=0,
            total=len(cases),
            public_results=[],
            hidden_results=[],
            created_at=now(),
        )
        db.add(row)
        db.flush()
        return row.id, cases, problem.language, problem.answer_kind, problem.support_code or ""


async def evaluate(code, case, language, answer_kind="program", support_code="", *, example=True):
    run = execute_java if language == "java" else execute_python
    if language == "java":
        try:
            code = assemble_java(code, answer_kind, support_code, case.get("testcode", ""))
        except ValueError as err:
            return {"status": "compile_error", "stderr": str(err)} if example else {"status": "compile_error"}
    result = await run(code, case["stdin"])
    actual = result.stdout.replace("\r\n", "\n").rstrip("\n")
    expected = case["expected"].replace("\r\n", "\n").rstrip("\n")
    if result.timed_out:
        status = "timeout"
    elif language == "java" and result.compile_error:
        status = "compile_error"
    elif result.exit_code != 0:
        status = "runtime_error"
    elif actual == expected:
        status = "passed"
    else:
        status = "failed"
    if not example:
        return {"status": status}
    visible = {k: case[k] for k in ("stdin", "expected", "testcode") if k in case}
    if not support_code:
        visible.update(actual=result.stdout, stderr=result.stderr)
    elif status == "passed":
        visible["actual"] = case["expected"]
    elif status == "failed":
        lines = zip_longest(actual.split("\n"), expected.split("\n"))
        visible["first_difference_line"] = next(i for i, (a, e) in enumerate(lines, 1) if a != e)
    return {**visible, "status": status}


async def execute_chat_example(
    request: Request, user: CurrentUser, session_id: int, code: str, stdin: str,
    *, language: str = "python", example: int | None = None,
):
    if example is None:
        runner = execute_java if language == "java" else execute_python
        request.app.state.account_limiter.consume("python_lab", user.user_id, 60)
        async with request.app.state.sandbox_queue.slot():
            return await runner(code, stdin)

    def read_public_example():
        uid = int(user.user_id)
        with request.app.state.runtime.session_factory() as db:
            link = db.scalar(select(Chat).where(
                Chat.student_id == uid, Chat.session_id == session_id,
            ))
            if link is not None:
                problem = student_problem(db, link.assignment_id, link.problem_id, uid)
                if problem.language == language == "java" and 1 <= example <= len(problem.public_tests):
                    case = problem.public_tests[example - 1]
                    if case.get("precheck", True) and case.get("show_result", True):
                        return case, problem.answer_kind, problem.support_code or ""
        raise APIError(404, "PUBLIC_EXAMPLE_UNAVAILABLE", "No runnable public example at this index.")

    case, answer_kind, support = await complete_in_thread(read_public_example)
    request.app.state.account_limiter.consume("python_lab", user.user_id, 60)
    async with request.app.state.sandbox_queue.slot():
        return await evaluate(code, case, language, answer_kind, support, example=True)


def finish_attempt(factory, attempt_id, public, hidden, status):
    with factory.begin() as db:
        row = db.get(Attempt, attempt_id)
        row.public_results, row.hidden_results = public, hidden
        row.passed = sum(case["status"] == "passed" for case in public + hidden)
        row.status = status or ("passed" if row.passed == row.total else "failed")
        return attempt_view(row)


async def grade(aid, pid, body, request, user, kind):
    uid = int(user.user_id)
    request.app.state.account_limiter.consume("python_lab", user.user_id, 60)
    key = (uid, body.request_key) if body.request_key else None
    async with request.app.state.sandbox_queue.slot(key):
        return await grade_submission(request.app.state.runtime.session_factory, aid, pid, uid, body, kind)


@router.get("/queue/{request_key}")
async def queue_status(request_key: str, request: Request, user: CurrentUser):
    state = request.app.state.sandbox_queue.jobs.get((int(user.user_id), request_key), "inactive")
    return {"status": state}


async def grade_submission(factory, aid, pid, uid, body, kind):
    creation = asyncio.create_task(
        asyncio.to_thread(start_attempt, factory, aid, pid, uid, body.code, kind)
    )
    try:
        attempt, cases, language, answer_kind, support = await complete_before_cancelling(creation)
    except asyncio.CancelledError:
        # The short transaction may already have committed before disconnection.
        if not creation.cancelled() and creation.exception() is None:
            created_id = creation.result()[0]
            await complete_in_thread(lambda: finish_attempt(factory, created_id, [], [], "error"))
        raise
    visible_results, private_results = [], []
    try:
        for case, example in cases:
            result = await evaluate(body.code, case, language, answer_kind, support, example=example)
            if case.get("show_result", example):
                visible_results.append(result)
            else:
                private_results.append({**case, **result})
    except Exception, asyncio.CancelledError:
        await complete_in_thread(
            lambda: finish_attempt(factory, attempt, visible_results, private_results, "error")
        )
        raise
    return await complete_in_thread(
        lambda: finish_attempt(factory, attempt, visible_results, private_results, None)
    )


def present_attempt(attempt, view_language):
    return {**attempt, "feedback_html": feedback_html(attempt["public_results"], view_language)}


@router.post(problem_path + "/run")
async def run(aid: int, pid: int, body: Answer, request: Request, user: CurrentUser, view_language: Literal["zh", "en"] = "zh"):
    return present_attempt(await grade(aid, pid, body, request, user, "run"), view_language)


@router.post(problem_path + "/submit")
async def submit(aid: int, pid: int, body: Answer, request: Request, user: CurrentUser, view_language: Literal["zh", "en"] = "zh"):
    return present_attempt(await grade(aid, pid, body, request, user, "submit"), view_language)


@router.get(problem_path + "/submissions")
def history(aid: int, pid: int, request: Request, user: CurrentUser, view_language: Literal["zh", "en"] = "zh"):
    with request.app.state.runtime.session_factory() as db:
        uid = int(user.user_id)
        student_problem(db, aid, pid, uid)
        rows = db.scalars(
            select(Attempt)
            .where(Attempt.problem_id == pid, Attempt.student_id == uid, Attempt.kind == "submit")
            .order_by(Attempt.id.desc())
        )
        return {"submissions": [present_attempt(attempt_view(row), view_language) for row in rows]}


@router.get("/assignments/{aid}/gradebook")
def gradebook(aid: int, request: Request, user: CurrentUser, view_language: Literal["zh", "en"] = "zh"):
    with request.app.state.runtime.session_factory() as db:
        a, role = assignment_access(db, aid, int(user.user_id))
        if role != "teacher":
            raise missing()
        rows = db.execute(
            roster_query(a.course_id)
            .join(Recipient, Recipient.student_id == Member.user_id)
            .where(Recipient.assignment_id == aid)
        )
        students = {
            m.user_id: {"id": m.user_id, "name": name, "group": m.group, "submissions": []}
            for m, name in rows
        }
        attempts = db.scalars(
            select(Attempt)
            .join(Problem)
            .where(
                Problem.assignment_id == aid,
                Attempt.kind == "submit",
                Attempt.student_id.in_(students),
            )
            .order_by(Attempt.id.desc())
        )
        for row in attempts:
            students[row.student_id]["submissions"].append(present_attempt(attempt_view(row), view_language))
        return {"students": list(students.values())}


@router.post(problem_path + "/chat")
def chat(aid: int, pid: int, body: Draft, request: Request, user: CurrentUser):
    uid = int(user.user_id)
    with request.app.state.runtime.session_factory.begin() as db:
        # A recipient already exists before first click. Serialize creation even if
        # both tabs open a chat before either can see the other's link.
        locked = db.scalar(
            select(Recipient)
            .where(Recipient.assignment_id == aid, Recipient.student_id == uid)
            .with_for_update()
        )
        if locked is None:
            raise missing()
        problem = student_problem(db, aid, pid, uid)
        link = db.get(Chat, (uid, aid, pid))
        if link is None:
            timestamp = now()
            session = ChatSession(
                user_id=uid,
                title=problem.title[:100],
                title_is_manual=True,
                created_at=timestamp,
                updated_at=timestamp,
                last_activity_at=timestamp,
            )
            db.add(session)
            db.flush()
            link = Chat(
                student_id=uid,
                assignment_id=aid,
                problem_id=pid,
                session_id=session.chat_session_id,
            )
            db.add(link)
        link.code = body.code
        latest = db.scalar(
            select(Attempt)
            .where(
                Attempt.student_id == uid, Attempt.problem_id == pid, Attempt.status != "pending"
            )
            .order_by(Attempt.id.desc())
            .limit(1)
        )
        if latest:
            link.visible_result = {
                "status": latest.status,
                "kind": latest.kind,
                "matches_draft": latest.code == body.code,
                "public_results": [
                    {k: v[:500] if isinstance(v, str) else v for k, v in r.items()}
                    for r in latest.public_results[:3]
                ],
            }
        return {"session_id": str(link.session_id)}
