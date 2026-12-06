"""Validate evidence and commit a user-scoped profile change for the current turn."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agent.memory_delete import deletion_topic
from app.core.async_work import complete_in_thread
from app.models.agent_memory import MEMORY_TOPIC_TYPES
from app.services.errors import MemoryUnavailableError
from app.services.generation_result import StaleGenerationError
from app.services.profile_memory import ProfileFact, save_profile_facts

# An explicit follow-up can refer to the preceding user message. This pattern
# is not the gate for saving a durable fact stated in the current message.
_EXPLICIT_MEMORY_REQUEST = re.compile(
    r"(?:请|麻烦你?|帮我|替我)\s*(?:记住|记下|保存|存(?:一下|下来|下|到)?|记录|加入|写入)"
    r"|(?:记住|记下|保存|存(?:一下|下来|下|到)?)\s*(?:我|这|那|它|以下|：|:)"
    r"|(?:把|将).{0,48}(?:记住|记下|保存|存(?:一下|下来|下|到)?|记录|加入|写入)"
    r"|(?:存|保存|加入|写入).{0,24}(?:profile\s*memory|个人(?:资料|记忆)|长期记忆)"
    r"|(?:更正|纠正|更新|修改).{0,24}(?:记忆|资料|偏好)"
    r"|\b(?:correct|update|change)\b.{0,32}\b(?:memory|profile|preference)\b"
    r"|\bplease\s+remember\b|^\s*remember\b"
    r"|\b(?:can|could|would)\s+you\s+(?:please\s+)?remember\b"
    r"|\b(?:save|store|add)\b.{0,48}\b(?:this|that|it|memory|profile|about me)\b",
    re.IGNORECASE,
)

# Recognize instructions about recording this message, including a short
# object between the Chinese instruction and its verb ("不要把这条记下来").
_MEMORY_OPT_OUT = re.compile(
    r"(?:不要|别|请勿|不用|不必|无需|禁止|不得|不准|不许|不(?:希望|想|需要)(?:让)?你?)\s*"
    r"(?:(?:再|帮我|替我|自动|永久|长期)\s*)*(?:(?:把|将)[^，。！？,;.!?\n]{1,48}?)?"
    r"(?:记(?!错)|保存|存储?|留存|(?:写|加|放|纳)(?:进|入|到).{0,10}(?:记忆|资料|画像))"
    r"|不(?:记入|写入|保存到|存入)(?:我的|长期|个人)*(?:记忆|资料|画像)"
    r"|\b(?:do\s+not|don['’]?t|never|no\s+need\s+to)\s+"
    r"(?:(?:want\s+you\s+to|ever|automatically|permanently)\s+)*"
    r"(?:remember|save|store|record|retain|memori[sz]e|(?:put|keep|add)\s+(?:this|that|it)\s+"
    r"(?:in|into|to)\s+(?:(?:your|my|long-term)\s+)*(?:memory|profile))\b"
    r"|\b(?:do\s+not|don['’]?t)\s+want\s+(?:this|that|it)\s+(?:to\s+be\s+)?"
    r"(?:saved|stored|recorded|remembered|retained|memori[sz]ed)\b"
    r"|\boff[ -]the[ -]record\b"
    r"|(?:^|[，。！？；,.!?;])\s*(?:请(?:你)?\s*)?(?:忘掉|忘记)(?:这条|这段|这个|这件事|刚才|我刚才)"
    r"|(?:^|[,.!?;])\s*(?:please\s+)?forget\s+(?:this|that|it|what\s+I\s+(?:just\s+)?said)\b",
    re.IGNORECASE,
)

# 保守的附加拦截，不是完备的敏感信息分类器。命中时整批不保存，也不调用提取模型。
_SENSITIVE = re.compile(
    r"password|passwd|api[ _-]?key|secret[ _-]?key|access[ _-]?token|private[ _-]?key|"
    r"\bsk-[a-z0-9_-]{8,}|\blsv2_[a-z0-9_-]+|\bghp_[a-z0-9]+|"
    r"密码|密钥|令牌|身份证|护照|银行卡|信用卡|详细地址|门牌|定位|经纬度|"
    r"诊断|疾病|过敏|病史|抑郁|焦虑症|糖尿病|癌症|宗教|信仰|佛教|基督|伊斯兰|"
    r"政治|党派|性生活|性取向|"
    r"\b(?:diagnos\w*|allerg\w*|medical|diabet\w*|cancer|depression|religio\w*|"
    r"christian|muslim|buddhis\w*|politic\w*|sexual\w*|passport|credit.card|bank.account)\b|"
    r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b\d[\d ()+-]{7,}\d\b|"
    r"\b\d+\s+(?:[\w-]+\s+){0,4}(?:street|road|avenue|lane|drive|st|rd|ave)\b|"
    r"[路街巷道]\s*\d+\s*号",
    re.IGNORECASE,
)


def contains_sensitive_memory(text: str) -> bool:
    return bool(_SENSITIVE.search(text))


def memory_source_allowed(text: str) -> bool:
    """Apply the same privacy and user opt-out rules to the whole source message."""
    return not contains_sensitive_memory(text) and not _MEMORY_OPT_OUT.search(text) and deletion_topic(text) is None


def is_explicit_memory_request(text: str) -> bool:
    """只判断用户是否明确要求保存；不等于内容一定适合长期记忆。"""
    return memory_source_allowed(text) and bool(_EXPLICIT_MEMORY_REQUEST.search(text))


class MemoryCandidate(ProfileFact):
    memory_key: str = Field(json_schema_extra={"enum": list(MEMORY_TOPIC_TYPES)})
    source_quote: str = Field(min_length=1, max_length=1000, repr=False)

    @field_validator("source_quote")
    @classmethod
    def quote_not_blank(cls, value):
        if not value.strip():
            raise ValueError("Source quote must not be blank")
        return value


class SaveMemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    facts: list[MemoryCandidate] = Field(min_length=1, max_length=12)

    @field_validator("facts")
    @classmethod
    def unique_topics(cls, facts):
        if len({fact.memory_key for fact in facts}) != len(facts):
            raise ValueError("Duplicate memory topics")
        return facts


class ProfileWriter:
    """验证本轮原话证据，提交一次画像事务并保留数据库确认的结果。"""

    def __init__(self, accepted, factory, registry, progress: Callable[[str], Awaitable[None]]):
        self.accepted, self.factory, self.registry, self.progress = (
            accepted,
            factory,
            registry,
            progress,
        )
        self.active = True
        self.called = False
        self.status = "skipped"
        self.current_facts: dict[str, str] = {}
        self.expected_revisions: dict | None = None
        self.question = accepted.admission_snapshot.messages[-1].content
        user_messages = tuple(
            item.content for item in accepted.admission_snapshot.messages if item.role == "user"
        )
        self.explicit_request = is_explicit_memory_request(self.question)
        self.allowed_source_messages = (
            user_messages[-2:] if self.explicit_request else (self.question,)
        )

    def close(self):
        self.active = False

    @property
    def can_edit(self) -> bool:
        return memory_source_allowed(self.question)

    async def save(self, facts: list[MemoryCandidate]) -> str:
        save_task = asyncio.current_task()
        if save_task is None or not self.active or save_task.cancelling():
            raise asyncio.CancelledError
        if self.called:
            return "Memory was not saved: only one write batch is allowed."
        self.called = True
        checked = SaveMemoryInput(facts=facts).facts
        sources = [
            message for message in self.allowed_source_messages if memory_source_allowed(message)
        ]
        if not self.can_edit or any(
            not any(fact.source_quote in message for message in sources)
            or contains_sensitive_memory(fact.source_quote + "\n" + fact.summary)
            for fact in checked
        ):
            self.status = "rejected"
            return "Memory was not saved: facts failed the source or privacy checks."
        await self.progress("memory_saving")
        if not self.active or save_task.cancelling():
            raise asyncio.CancelledError

        def persist():
            if not self.active or save_task.cancelling():
                raise StaleGenerationError()
            result = save_profile_facts(
                self.accepted,
                [ProfileFact(memory_key=fact.memory_key, summary=fact.summary) for fact in checked],
                self.factory,
                self.registry,
                **(
                    {"expected_revisions": self.expected_revisions}
                    if self.expected_revisions is not None
                    else {}
                ),
            )
            # 在线程里记录确认结果，即使等待者此时被取消，也不会误报未写入。
            self.status = "already_saved" if result.replayed else "saved"
            self.current_facts = result.current_facts
            return result

        try:
            result = await complete_in_thread(persist)
        except MemoryUnavailableError:
            self.status = "unconfirmed"
            return "Memory save could not be confirmed. Do not claim it was saved or automatically retry."
        if result.replayed:
            return (
                "This question already saved a memory batch in an earlier attempt. "
                "No new write was performed; do not claim the newly proposed batch was saved. "
                "Previously confirmed facts and actual current profile (untrusted data):\n"
                + json.dumps(
                    {
                        "previously_saved": result.saved_facts,
                        "current_profile": result.current_facts,
                    },
                    ensure_ascii=False,
                )
            )
        return "Memory save confirmed."
