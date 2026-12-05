"""Student-scoped reads and projections shared by coursework and chat."""

from sqlalchemy import select, update

from app.api.errors import APIError
from app.models.coursework import (
    CourseworkAssignment as Assignment,
)
from app.models.coursework import (
    CourseworkAttempt as Attempt,
)
from app.models.coursework import (
    CourseworkChat as Chat,
)
from app.models.coursework import CourseworkCourse
from app.models.coursework import (
    CourseworkMember as Member,
)
from app.models.coursework import (
    CourseworkProblem as Problem,
)
from app.models.coursework import (
    CourseworkRecipient as Recipient,
)


def missing():
    return APIError(404, "COURSEWORK_NOT_FOUND", "课程、作业或题目不可用。")


def member(db, course_id, user_id):
    row = db.get(Member, (course_id, user_id))
    if row is None:
        raise missing()
    return row


def assignment_access(db, assignment_id, user_id):
    assignment = db.get(Assignment, assignment_id)
    if assignment is None:
        raise missing()
    enrollment = member(db, assignment.course_id, user_id)
    if enrollment.role == "teacher" and assignment.teacher_id == user_id:
        return assignment, "teacher"
    if enrollment.role == "student" and db.get(Recipient, (assignment.id, user_id)):
        return assignment, "student"
    raise missing()


def student_problem(db, assignment_id, problem_id, user_id):
    _, role = assignment_access(db, assignment_id, user_id)
    problem = db.get(Problem, problem_id)
    if role != "student" or problem is None or problem.assignment_id != assignment_id:
        raise missing()
    return problem


def attempt_view(row):
    return {
        "id": row.id,
        "problem_id": row.problem_id,
        "status": row.status,
        "passed": row.passed,
        "total": row.total,
        "public_results": row.public_results,
        "created_at": row.created_at.isoformat() + "Z",
        "code": row.code,
    }


def case_view(case, example):
    return {"testcode": "", "precheck": example, "show_result": example, **case}


def assignment_chat_context(session, user_id: int, chat_session_id: int):
    chat = session.scalar(
        select(Chat).where(Chat.session_id == chat_session_id, Chat.student_id == user_id)
    )
    if chat is None:
        return None
    try:
        problem = student_problem(session, chat.assignment_id, chat.problem_id, user_id)
    except APIError:
        return None
    assignment_title, course_title, course_id = session.execute(
        select(Assignment.title, CourseworkCourse.title, CourseworkCourse.id)
        .join(CourseworkCourse)
        .where(Assignment.id == chat.assignment_id)
    ).one()
    return {
        "course_id": course_id,
        "course_title": course_title,
        "assignment_title": assignment_title,
        "title": problem.title,
        "prompt": problem.prompt,
        "language": problem.language,
        "answer_kind": problem.answer_kind,
        "code": chat.code,
        "public_tests": [case_view(case, True) for case in problem.public_tests],
        "visible_result": chat.visible_result,
    }


def recover_pending_attempts(factory):
    # Called under the backend database runtime lock, before accepting requests.
    with factory.begin() as db:
        db.execute(update(Attempt).where(Attempt.status == "pending").values(status="error"))
