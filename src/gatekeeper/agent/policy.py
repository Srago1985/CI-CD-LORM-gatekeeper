"""Детерминированная проверка политики перед каждым вызовом инструмента агента."""
from gatekeeper.agent.tools import Tool, ToolContext


def check(tool: Tool, ctx: ToolContext) -> str | None:
    """Возвращает причину отказа или None. Вывод модели здесь не учитывается."""
    if ctx.storage.agent_paused():
        return "agent is paused"
    if ctx.storage.agent_task_state(ctx.task["id"]) != "running":
        return "task is not running"
    level = ctx.storage.agent_capability_level(tool.capability)
    if level < tool.min_level:
        return f"capability {tool.capability} is L{level}, tool requires L{tool.min_level}"
    return None
