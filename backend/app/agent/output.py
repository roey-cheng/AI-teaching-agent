"""只读取主模型对外返回的文字；不把工具参数、记忆或 LangGraph 状态当成回复。"""

import re
from contextlib import asynccontextmanager
from dataclasses import dataclass

from langchain_core.messages import AIMessageChunk

from app.agent.budget_middleware import AgentToolUseNotAllowedError
from app.core.async_work import complete_before_cancelling


@asynccontextmanager
async def managed_agent_stream(stream):
    """消费可取消；关闭过程等完再传播重复取消，避免清理半途就释放运行占用。"""
    try:
        yield stream
    finally:
        await complete_before_cancelling(stream.aclose())


@dataclass(frozen=True)
class VisibleChunk:
    reasoning: str = ""
    answer: str = ""
    finish_reason: str | None = None


_TOOL_MARKUP = re.compile(r"<\s*/?\s*[|｜\s]+DSML[|｜\s]+(?:invoke|tool_calls|parameter)\b", re.I)


def displayed_answer(text: str) -> str:
    if not _TOOL_MARKUP.search(text):
        return text
    if re.search(r"[\u4e00-\u9fff]", text):
        return "这条旧回复包含未执行的工具调用文本，操作结果未确认。"
    return "This old reply contained tool instructions as text. The operation was not confirmed."


class AnswerStreamGuard:
    """Hold a possible tag across chunks. Provider syntax must never become a public answer."""

    def __init__(self):
        self.pending = ""

    def feed(self, text: str, *, final=False) -> str:
        text = self.pending + text
        self.pending = ""
        if _TOOL_MARKUP.search(text):
            raise ValueError("The provider returned literal tool markup")
        start = text.rfind("<")
        if not final and start >= 0 and re.fullmatch(
            r"<\s*/?\s*(?:[|｜\s]+(?:D(?:S(?:M(?:L(?:[|｜\s]+[a-z_]*)?)?)?)?)?)?", text[start:], re.I
        ):
            self.pending = text[start:]
            return text[:start]
        return text


def extract_visible_chunk(chunk, metadata: dict, *, allow_tools=False) -> VisibleChunk:
    if not isinstance(chunk, AIMessageChunk) or metadata.get("langgraph_node") != "model":
        return VisibleChunk()
    if not allow_tools and (
        chunk.tool_calls
        or chunk.invalid_tool_calls
        or chunk.tool_call_chunks
        or chunk.additional_kwargs.get("tool_calls")
    ):
        raise AgentToolUseNotAllowedError()
    reasoning = chunk.additional_kwargs.get("reasoning_content", "") or ""
    if not isinstance(reasoning, str):
        raise TypeError("Invalid model reasoning payload")
    answer = ""
    block_reasoning = ""
    if isinstance(chunk.content, str):
        answer = chunk.content
    else:
        for block in chunk.content:
            if isinstance(block, str):
                answer += block
            elif isinstance(block, dict):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    answer += block["text"]
                elif block.get("type") == "reasoning" and isinstance(block.get("reasoning"), str):
                    block_reasoning += block["reasoning"]
    # 有些适配器同时保留供应商字段和标准块，只取一份，避免重复展示。
    return VisibleChunk(
        reasoning or block_reasoning, answer, chunk.response_metadata.get("finish_reason")
    )
