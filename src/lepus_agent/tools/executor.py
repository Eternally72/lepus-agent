import asyncio
import inspect
import json
import logging
from collections.abc import Callable, Sequence
from time import perf_counter_ns

from lepus_agent.events import NO_EVENTS, RunEvents
from lepus_agent.tracing import Trace

from .base import Permission, ToolCall, ToolDeclined, ToolExecutionError, ToolResult
from .permissions import ToolPolicy
from .registry import ToolRegistry

logger = logging.getLogger(__name__)


async def execute_tool(
    call: ToolCall,
    registry: ToolRegistry,
    *,
    policy: ToolPolicy | None = None,
    events: RunEvents = NO_EVENTS,
    step: int | None = None,
    check_active: Callable[[], None] | None = None,
    diagnostics: dict | None = None,
) -> ToolResult:
    def emit(kind: str, detail: str | None = None) -> None:
        if diagnostics is not None:
            diagnostics.update(outcome=kind, reason=detail)
        events.emit(
            kind, step=step, tool_name=call.name, tool_call_id=call.id, detail=detail
        )

    tool = registry.get(call.name)
    if tool is None:
        if policy and policy.optional_permission(call.name) == Permission.DENY:
            if diagnostics is not None:
                diagnostics["registered_name"] = call.name
            emit("tool.denied")
            return ToolResult(call.id, f"权限拒绝：{call.name} 未执行")
        emit("tool.failed", "unknown_tool")
        return ToolResult(call.id, f"工具调用失败：未知工具 {call.name}")
    if diagnostics is not None:
        diagnostics["registered_name"] = tool.definition.name

    logger.debug("执行工具 %s，调用 ID %s", call.name, call.id)
    try:
        arguments = json.loads(call.arguments)
        if not isinstance(arguments, dict):
            raise TypeError("参数必须是 JSON 对象")
    except (ValueError, TypeError) as exc:
        emit("tool.failed", "invalid_arguments")
        return ToolResult(call.id, f"工具调用失败：{exc}")

    policy = policy or ToolPolicy()
    permission = policy.permission_for(tool)
    allowed = permission == Permission.ALLOW
    if permission == Permission.ASK:
        try:
            preview = tool.for_approval(call)
        except ToolExecutionError as exc:
            emit("tool.failed", "invalid_arguments")
            return ToolResult(call.id, f"无法请求确认：{exc}")
        except ValueError, TypeError:
            emit("tool.failed", "invalid_arguments")
            return ToolResult(call.id, "无法生成有效确认预览，请检查工具参数")
        emit("tool.approval_requested")
        started = perf_counter_ns()
        try:
            allowed = policy.confirm is not None and await policy.confirm(preview)
        except asyncio.CancelledError:
            emit("tool.cancelled")
            raise
        finally:
            if diagnostics is not None:
                diagnostics["approval_ms"] = (perf_counter_ns() - started) / 1e6
    if not allowed:
        emit("tool.denied")
        return ToolResult(call.id, f"权限拒绝：{call.name} 未执行")

    # A confirmation may have suspended the turn while its grant was revoked.
    if check_active:
        check_active()
    emit("tool.started", tool.effect)
    try:
        if tool.include_call_id:
            content = tool.handler(call_id=call.id, **arguments)
        else:
            content = tool.handler(**arguments)
        if inspect.isawaitable(content):
            content = await content
        if not isinstance(content, str):
            raise TypeError("工具必须返回字符串")
    except ToolDeclined:
        emit("tool.denied")
        return ToolResult(call.id, f"用户拒绝了 {call.name} 的变更")
    except ToolExecutionError as exc:
        # Sandbox reports include known nonzero exits and rejected launches.
        # An unexpected handler exception may instead leave a write in doubt.
        emit(
            "tool.failed",
            "sandbox_failed" if tool.effect == "sandbox" else "execution_error",
        )
        return ToolResult(call.id, f"工具执行失败：{exc}")
    except (ValueError, TypeError) as exc:
        emit("tool.failed", "invalid_input")
        return ToolResult(call.id, f"工具调用失败：{exc}")
    except asyncio.CancelledError:
        emit("tool.cancelled")
        raise
    except TimeoutError:
        emit("tool.failed", "timeout")
        return ToolResult(call.id, f"工具调用失败：{call.name} 执行超时")
    except Exception:
        emit("tool.failed", "execution_error")
        logger.exception("工具 %s 执行异常，调用 ID %s", call.name, call.id)
        return ToolResult(call.id, f"工具调用失败：{call.name} 执行异常")
    emit("tool.succeeded")
    return ToolResult(call.id, content)


async def execute_calls(
    calls: Sequence[ToolCall],
    registry: ToolRegistry,
    *,
    policy: ToolPolicy | None = None,
    events: RunEvents = NO_EVENTS,
    step: int | None = None,
    check_active: Callable[[], None] | None = None,
    trace: Trace | None = None,
    reuse: Callable[[int, ToolCall], ToolResult | None] | None = None,
    finished: Callable[[ToolResult], None] | None = None,
) -> list[ToolResult]:
    """Finish each call before starting the next one in the same assistant turn."""
    # Validate the entire batch before any handler can change external state.
    seen: set[str] = set()
    for call in calls:
        if not isinstance(call.id, str) or not call.id.strip() or call.id in seen:
            raise ValueError("同一批工具调用的调用 ID 必须非空且唯一")
        tool = registry.get(call.name)
        if len(calls) > 1 and tool and tool.standalone:
            raise ValueError(f"{call.name} 必须单独调用")
        seen.add(call.id)

    results = []
    trace = trace if trace is not None else Trace(None)
    for index, call in enumerate(calls):
        if reuse and (result := reuse(index, call)) is not None:
            results.append(result)
            continue
        with trace.span(
            "tool.execute", step=step, name=call.name, call_id=call.id
        ) as info:
            results.append(
                await execute_tool(
                    call,
                    registry,
                    policy=policy,
                    events=events,
                    step=step,
                    check_active=check_active,
                    diagnostics=info if trace else None,
                )
            )
        if finished:
            finished(results[-1])
    return results
