"""The same enrollment and file-version grants govern retrieval and original files."""

from sqlalchemy import select

from app.models.coursework import CourseworkMaterial as Material, CourseworkMember as Member


def visible_materials(factory, user_id, *, course_id=None):
    statement = (
        select(Material.source, Material.sha256)
        .join(Member, Member.course_id == Material.course_id)
        .where(Member.user_id == user_id, Member.role.in_(("student", "teacher")))
    )
    if course_id is not None:
        statement = statement.where(Material.course_id == course_id)
    with factory() as session:
        return {(source, sha256) for source, sha256 in session.execute(statement)}
