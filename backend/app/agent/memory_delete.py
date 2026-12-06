"""Recognize a direct request to remove one named profile topic."""
import re


TOPICS = {
    "preference.language": ("语言偏好", "回答语言", "语言", "language preference", "preferred language"),
    "preference.explanation_style": ("讲解风格", "解释风格", "讲解方式", "explanation style"),
    "preference.detail_level": ("详细程度", "detail level"),
    "preference.example_style": ("示例偏好", "举例方式", "example style"),
    "preference.code_style": ("代码风格", "code style"),
    "preference.hint_style": ("提示风格", "提示方式", "hint style"),
    "preference.pacing": ("学习节奏", "讲解节奏", "pacing"),
    "preference.knowledge_connections": ("知识关联", "knowledge connections"),
    "learning.goal": ("学习目标", "learning goal"),
    "programming.level": ("编程水平", "programming level"),
    "programming.languages": ("编程语言", "programming languages"),
    "programming.known_concepts": ("已学概念", "known concepts"),
}

_NAMES = {name: key for key, names in TOPICS.items() for name in (key, *names)}
_DELETE = r"(?:删(?:除|掉)?|清除|移除|忘(?:记|掉))"
_TOPIC = r"(?:关于|对)?(?:我的?|我)?(?:关于)?(.+?)(?:的)?(?:这条|那条)?(?:偏好记录|记忆|记录)?"
_ZH = re.compile(r"(?:请你?|麻烦你?)?(?:帮我|帮忙)?(?:"
                 + _DELETE + r"(?:一下)?" + _TOPIC + r"|(?:把|将)" + _TOPIC
                 + r"(?:给)?" + _DELETE + r")(?:掉|一下)?(?:吧|了)?[。！!]?")
_EN = re.compile(r"(?:please\s+)?(?:delete|forget|remove|erase)\s+(?:my\s+|the\s+)?(.+?)(?:\s+memory)?[.!]?", re.I)


def deletion_topic(question: str) -> str | None:
    text = question.strip().casefold()
    match = _EN.fullmatch(text) or _ZH.fullmatch(text)
    if match:
        name = next(group for group in match.groups() if group is not None)
        return _NAMES.get(name.strip())
    return None
