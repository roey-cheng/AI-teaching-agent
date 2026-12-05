"""Server-local administration for course setup and versioned course files."""

import argparse
import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.config import load_database_settings
from app.db.engine import build_database_engine
from app.db.runtime_guard import DatabaseRuntimeAlreadyActiveError, DatabaseRuntimeLock
from app.models.coursework import CourseworkCourse as Course
from app.models.coursework import CourseworkMaterial as Material
from app.models.coursework import CourseworkMember as Member
from app.models.user import User
from app.rag.index import digest
from app.schemas._validation import normalize_email_input


def bootstrap(db, email, title):
    title = title.strip()
    if not 1 <= len(title) <= 160:
        raise ValueError("Course title must have 1 to 160 characters.")
    uid = db.scalar(select(User.user_id).where(
        User.email == normalize_email_input(email), User.status == "ACTIVE"
    ))
    if uid is None:
        raise ValueError("Register and activate the specified account first.")
    teachers = select(Member).where(Member.role == "teacher")
    if db.scalar(teachers.limit(1)) is not None:
        existing = db.scalar(select(Course.id).join(Member).where(
            Member.user_id == uid, Member.role == "teacher", Course.title == title
        ).limit(1))
        if existing is not None:
            return existing
        raise ValueError("A course teacher already exists. Use the teacher dashboard.")
    course = Course(title=title)
    db.add(course)
    db.flush()
    db.add(Member(course_id=course.id, user_id=uid, role="teacher"))
    return course.id


def bind_files(db, course_id, files):
    if db.get(Course, course_id) is None:
        raise ValueError("Unknown course.")
    for path in files:
        if not path.is_file() or path.is_symlink() or path.suffix.lower() not in {".pdf", ".pptx"}:
            raise ValueError(f"Expected a regular PDF or PPTX file: {path.name}")
        version = digest(path)
        if db.get(Material, (course_id, path.name, version)) is None:
            db.add(Material(course_id=course_id, source=path.name, sha256=version))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("bootstrap")
    first.add_argument("--email", required=True)
    first.add_argument("--title", required=True)
    bind = commands.add_parser("bind-files")
    bind.add_argument("--course-id", type=int, required=True)
    bind.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    if getattr(os, "geteuid", lambda: -1)() != 0:
        parser.exit(1, "Run this command as a local Linux administrator (root).\n")
    engine = build_database_engine(load_database_settings())
    try:
        # Separate from the running web service's lock. Serialize admin commands on this DB.
        lock = DatabaseRuntimeLock(engine)
        lock.name = lock.name.replace("ai-teaching-runtime:", "ai-teaching-course-admin:")
        with lock, sessionmaker(engine).begin() as db:
            if args.command == "bootstrap":
                cid = bootstrap(db, args.email, args.title)
            else:
                cid = args.course_id
                bind_files(db, cid, args.files)
        print(f"Course {cid}: {args.command} complete.")
    except (ValueError, DatabaseRuntimeAlreadyActiveError) as exc:
        parser.exit(1, f"{exc}\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
