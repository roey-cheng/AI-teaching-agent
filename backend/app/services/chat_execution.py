"""新发送和失败重试共用的异步执行器；内部后端入口，不是 HTTP/SSE 路由。"""

import asyncio
import math
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from uuid import uuid4

from langchain_core.messages import messages_to_dict
from openai import APITimeoutError
from sqlalchemy.orm import Session, sessionmaker

from app.agent.factory import SessionChatGraphCache
from app.agent.memory_delete import deletion_topic
from app.agent.input_policy import AgentInputPolicy
from app.agent.orchestrator import ChatAttemptState, validate_protocol
from app.agent.output import AnswerStreamGuard, extract_visible_chunk, managed_agent_stream
from app.agent.run_context import build_chat_run_dependencies
from app.services.chat_image import read_screenshot
from app.agent.tracing import async_agent_tracing
from app.core.async_work import complete_in_thread
from app.core.config import ModelSettings, TracingSettings
from app.schemas import (
    AgentProgressData,
    DuplicateMessageResponse,
    MessageDeltaData,
    MessageDoneData,
    MessageErrorData,
    MessageStartData,
    ReasoningDeltaData,
    RetryMessageRequest,
    SendMessageRequest,
    StreamError,
    UserResponse,
)
from app.schemas.stream import ModelStepData
from app.services.chat_checkpoints import (
    completed_checkpoint_id,
    current_user_message,
    prepare_checkpoint_run,
)
from app.services.generation_quota import GenerationQuota
from app.services.generation_registry import GenerationRegistry
from app.services.generation_result import settle_generation
from app.services.message_retry import accept_failed_message_retry
from app.services.message_submission import AcceptedMessage, accept_user_message

ChatEvent = (
    MessageStartData
    | AgentProgressData
    | ReasoningDeltaData
    | MessageDeltaData
    | MessageDoneData
    | MessageErrorData
    | ModelStepData
)


class EventDeliveryError(Exception):
    """消费者断开/处理失败；不能继续假装完成或向坏掉的消费者再次发送。"""

    def __init__(self):
        super().__init__("Chat event delivery was interrupted.")


async def execute_chat_turn(
    current_user: UserResponse,
    session_id: str,
    request: SendMessageRequest,
    session_factory: sessionmaker[Session],
    registry: GenerationRegistry,
    *,
    model_settings: ModelSettings,
    tracing_settings: TracingSettings,
    input_policy: AgentInputPolicy,
    check_new_message: Callable[[SendMessageRequest], None],
    on_event: Callable[[ChatEvent], Awaitable[None]],
    timeout_seconds: float = 200,
    quota: GenerationQuota | None = None,
    session_graph_cache: SessionChatGraphCache | None = None,
    sandbox_runner=None,
) -> MessageDoneData | MessageErrorData | DuplicateMessageResponse:
    """调用方先认证，传应用共享 registry 和真实限流检查。严禁作为匿名公开模型代理。

    on_event 接收结构化事件；未来 SSE 层负责序列化，并在断线时取消本协程。
    不采用调用方可能遗弃的裸 async generator，不脱离请求偷偷继续生成。
    准入/结算错误向外抛安全业务异常；已接收的模型失败返回 message_error。
    """
    scope = accept_user_message(
        current_user,
        session_id,
        request,
        session_factory,
        registry,
        check_new_message=check_new_message,
        input_policy=input_policy,
        quota=quota,
    )
    return await _execute_with_scope(
        scope,
        session_factory,
        registry,
        model_settings=model_settings,
        tracing_settings=tracing_settings,
        input_policy=input_policy,
        on_event=on_event,
        timeout_seconds=timeout_seconds,
        quota=quota,
        session_graph_cache=session_graph_cache,
        sandbox_runner=sandbox_runner,
    )


async def execute_chat_retry(
    current_user: UserResponse,
    session_id: str,
    message_id: str,
    request: RetryMessageRequest,
    session_factory: sessionmaker[Session],
    registry: GenerationRegistry,
    *,
    model_settings: ModelSettings,
    tracing_settings: TracingSettings,
    input_policy: AgentInputPolicy,
    check_retry: Callable[[RetryMessageRequest], None],
    on_event: Callable[[ChatEvent], Awaitable[None]],
    timeout_seconds: float = 120,
    quota: GenerationQuota | None = None,
    session_graph_cache: SessionChatGraphCache | None = None,
    sandbox_runner=None,
) -> MessageDoneData | MessageErrorData | DuplicateMessageResponse:
    """重试原问题；不是发送同样文字的新消息，也不是重新生成成功答案。

    身份须已验证；check_retry 应使用与新发送同一份每用户限流器。
    调用方取消时等待模型/提交清理，不在后台脱离作用域继续执行。
    """
    scope = accept_failed_message_retry(
        current_user,
        session_id,
        message_id,
        request,
        session_factory,
        registry,
        check_retry=check_retry,
        input_policy=input_policy,
        quota=quota,
    )
    return await _execute_with_scope(
        scope,
        session_factory,
        registry,
        model_settings=model_settings,
        tracing_settings=tracing_settings,
        input_policy=input_policy,
        on_event=on_event,
        timeout_seconds=timeout_seconds,
        quota=quota,
        session_graph_cache=session_graph_cache,
        sandbox_runner=sandbox_runner,
    )


async def _execute_with_scope(
    scope: AbstractContextManager[AcceptedMessage | DuplicateMessageResponse],
    session_factory: sessionmaker[Session],
    registry: GenerationRegistry,
    *,
    model_settings: ModelSettings,
    tracing_settings: TracingSettings,
    input_policy: AgentInputPolicy,
    on_event: Callable[[ChatEvent], Awaitable[None]],
    timeout_seconds: float,
    quota: GenerationQuota | None,
    session_graph_cache: SessionChatGraphCache | None,
    sandbox_runner,
) -> MessageDoneData | MessageErrorData | DuplicateMessageResponse:
    """两种准入之后走同一条记忆→回答→保存→清理路径，避免维护两套生成逻辑。"""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("Generation timeout must be positive and finite")
    if model_settings.name != input_policy.model_name:
        raise ValueError("Input policy and model must match")

    async def emit(event: ChatEvent):
        try:
            await on_event(event)
        except Exception:  # noqa: BLE001 -- 执行边界必须将任意模型/回调故障结算为失败，保留取消传播。
            raise EventDeliveryError() from None

    # __enter__ 在线程中执行。即使取消发生在提交期间，也保留清理所需的进入结果。
    entered = False
    attempt_state = None

    def enter():
        nonlocal entered
        result = scope.__enter__()
        entered = True
        return result

    try:
        accepted = await complete_in_thread(enter)
        if isinstance(accepted, DuplicateMessageResponse):
            return accepted  # 不创建模型，不发送另一套流，不再消耗生成额度。

        async def progress(stage):
            await emit(
                AgentProgressData.model_validate(
                    {"attempt_id": accepted.attempt_id, "stage": stage}
                )
            )

        try:
            async with asyncio.timeout(timeout_seconds) as deadline:
                await emit(
                    MessageStartData.model_validate(
                        {
                            "session_id": accepted.session_id,
                            "user_message_id": accepted.user_message_id,
                            "attempt_id": accepted.attempt_id,
                        }
                    )
                )
                # 事件名是已有 SSE 契约；这里只完成准入问题和画像准备，历史稍后由 checkpoint 恢复。
                await progress("context_ready")
                answer_parts = []
                guard = AnswerStreamGuard()
                finish_reason = None
                seen_reasoning = seen_answer = False
                output_bytes = 0
                step_bytes = 0
                attempt_state = ChatAttemptState(
                    accepted, session_factory, registry, progress, sandbox_runner
                )
                admission_snapshot = await attempt_state.load_profile_snapshot()
                if attempt_state.screenshot and not deletion_topic(attempt_state.profile_writer.question):
                    attempt_state.screenshot_evidence = await read_screenshot(
                        attempt_state.screenshot, attempt_state.profile_writer.question, model_settings
                    )
                    tracing_settings = tracing_settings.model_copy(update={"tracing": False})
                async with async_agent_tracing(tracing_settings):
                    run_dependencies = build_chat_run_dependencies(
                        admission_snapshot, attempt_state
                    )
                    # Select this conversation's graph only after admission has
                    # verified ownership; never share a graph across sessions.
                    if session_graph_cache is None:
                        raise RuntimeError(
                            "Chat execution requires a checkpoint-backed session graph cache"
                        )
                    chat_graph = session_graph_cache.get(
                        model_settings,
                        input_policy,
                        user_id=accepted.admission_snapshot.user_id,
                        session_id=accepted.session_id,
                    )
                    run_config = await prepare_checkpoint_run(chat_graph, accepted, session_factory)
                    await progress("agent_running")
                    stream = chat_graph.astream(
                        {"messages": [current_user_message(accepted)]},
                        config=run_config,
                        durability="sync",
                        stream_mode=["messages", "custom"],
                        context=run_dependencies,
                        subgraphs=False,
                    )
                    async with managed_agent_stream(stream):
                        async for kind, payload in stream:
                            if kind == "custom":
                                if not isinstance(payload, dict):
                                    raise TypeError("Invalid model step metadata")
                                event = ModelStepData.model_validate(
                                    {**payload, "attempt_id": accepted.attempt_id}
                                )
                                if event.phase in ("start", "tool"):
                                    guard = AnswerStreamGuard()
                                    step_bytes = 0
                                    answer_parts.clear()
                                    finish_reason = None
                                    seen_answer = False
                                await emit(event)
                                if event.phase == "final" and getattr(attempt_state, "deletion_reply", None):
                                    answer_parts[:] = [attempt_state.deletion_reply]
                                    finish_reason = "stop"
                                    await progress("answering")
                                    await emit(MessageDeltaData.model_validate({
                                        "attempt_id": accepted.attempt_id, "text": attempt_state.deletion_reply
                                    }))
                                continue
                            if getattr(attempt_state, "deletion_reply", None):
                                continue  # A database-confirmed reply was emitted by the final step.
                            chunk, metadata = payload
                            # 即便下游吞掉取消，也禁止继续输出/保存本次结果。
                            if deadline.expired():
                                raise TimeoutError
                            task = asyncio.current_task()
                            if task is not None and task.cancelling():
                                raise asyncio.CancelledError
                            if not isinstance(metadata, dict):
                                raise TypeError("Invalid model stream metadata")
                            if "teaching_context_summary" in metadata.get("tags", []):
                                continue  # Internal compaction is not the user's answer/reasoning.
                            visible = extract_visible_chunk(chunk, metadata, allow_tools=True)
                            output_bytes += len(visible.reasoning.encode("utf-8")) + len(
                                visible.answer.encode("utf-8")
                            )
                            step_bytes += len(visible.reasoning.encode("utf-8")) + len(
                                visible.answer.encode("utf-8")
                            )
                            # 额外内存保护，不冒充精确 token 计数；模型侧额度包含思考和正文。
                            if (
                                output_bytes > input_policy.output_tokens * 32 * 4
                                or step_bytes > input_policy.output_tokens * 32
                            ):
                                raise ValueError("Model output exceeded the execution size limit")
                            if visible.reasoning:
                                if not seen_reasoning:
                                    await progress("thinking")
                                    seen_reasoning = True
                                await emit(
                                    ReasoningDeltaData.model_validate(
                                        {
                                            "attempt_id": accepted.attempt_id,
                                            "text": visible.reasoning,
                                        }
                                    )
                                )
                            answer_delta = guard.feed(visible.answer, final=bool(visible.finish_reason))
                            if answer_delta:
                                if not seen_answer:
                                    await progress("answering")
                                    seen_answer = True
                                answer_parts.append(answer_delta)
                                await emit(
                                    MessageDeltaData.model_validate(
                                        {"attempt_id": accepted.attempt_id, "text": answer_delta}
                                    )
                                )
                            if visible.finish_reason is not None:
                                finish_reason = visible.finish_reason
                # stop 片段还不算成功：必须等图完整结束，中间件可能在最后拒绝工具调用。
                answer = "".join(answer_parts)
                if finish_reason != "stop" or not answer.strip():
                    raise ValueError("The model did not produce a complete answer")
                validate_protocol(attempt_state.protocol_messages)
                if deadline.expired():
                    raise TimeoutError
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError
                await progress("saving")
                checkpoint_id = await completed_checkpoint_id(chat_graph, accepted)

                def save_answer():
                    return settle_generation(
                        accepted,
                        session_factory,
                        registry,
                        answer=answer,
                        quota=quota,
                        protocol_messages=messages_to_dict(attempt_state.protocol_messages),
                        checkpoint_id=checkpoint_id,
                        checkpoint_parent_id=run_config.get("configurable", {})["checkpoint_id"],
                    )

                outcome = await complete_in_thread(save_answer)
        except asyncio.CancelledError, EventDeliveryError:
            # finally 退出准入作用域：核对已提交成功的回复，否则标中断，不再发送事件。
            raise
        except Exception as error:  # noqa: BLE001 -- 执行边界必须将任意模型/回调故障结算为失败，保留取消传播。
            code = (
                "GENERATION_TIMEOUT"
                if isinstance(error, (TimeoutError, APITimeoutError))
                else "MODEL_REQUEST_FAILED"
            )

            # 新事务核对提交结果：如果成功提交但连接返回失败，保留成功，不写相反状态。
            def save_error():
                if quota is None:
                    return settle_generation(accepted, session_factory, registry, error_code=code)
                return settle_generation(
                    accepted, session_factory, registry, error_code=code, quota=quota
                )

            outcome = await complete_in_thread(save_error)
    finally:
        if attempt_state is not None:
            attempt_state.close()
        if entered:
            # 先关闭模型流/跟踪并等在途线程，再核对数据库最终状态并匹配释放占用。
            await complete_in_thread(lambda: scope.__exit__(None, None, None))

    # 清理完成后才给调用方 terminal；若此时连接断开，数据库结果仍可由历史接口确认。
    if outcome.assistant is not None:
        terminal = MessageDoneData.model_validate(
            {"attempt_id": accepted.attempt_id, "assistant_message": outcome.assistant}
        )
    else:
        if outcome.error is None:
            raise RuntimeError("Generation outcome has neither an answer nor an error")
        terminal = MessageErrorData.model_validate(
            {
                "attempt_id": accepted.attempt_id,
                "error": StreamError.model_validate(
                    {
                        "code": outcome.error.code,
                        "message": outcome.error.message,
                        "request_id": f"req_{uuid4().hex}",
                    }
                ),
            }
        )
    await emit(terminal)
    return terminal
