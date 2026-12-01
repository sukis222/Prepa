"""Composition root for independently replaceable agents; stubs never invent grades."""

from collections.abc import Awaitable, Callable

from prepa.agents.orchestrator.router import AgentAction, AgentRouter
from prepa.schemas.tutoring import ToolRequest, ToolResult

Handler = Callable[[ToolRequest], Awaitable[ToolResult]]


async def check_homework(request: ToolRequest) -> ToolResult:
    return ToolResult(
        is_stub=True,
        text="ЗАГЛУШКА проверки ДЗ: работа получена, оценка не выставлена. "
        "Преподаватель должен ввести собственный результат проверки.",
    )


async def hint(request: ToolRequest) -> ToolResult:
    return ToolResult(
        is_stub=True,
        text="ЗАГЛУШКА подсказчика. Что дано и что требуется найти? "
        "Нарисуй схему и подумай, какой закон связывает известные величины. "
        "Напиши, на каком шаге возникло затруднение.",
    )


async def assessment(request: ToolRequest) -> ToolResult:
    return ToolResult(
        is_stub=True,
        text="ЗАГЛУШКА проверочной: подтверждённый краткий контекст "
        "передан инструменту. Задачи не созданы; выдача ученику недоступна.",
    )


async def summarize(request: ToolRequest) -> ToolResult:
    return ToolResult(
        is_stub=True,
        text="ЗАГЛУШКА суммаризатора. Распознавание записи и анализ "
        "не выполнялись. Введите проверенный итог и краткий контекст вручную.",
    )


def build_router(
    lesson: Handler,
    *,
    checker: Handler = check_homework,
    coach: Handler = hint,
    examiner: Handler = assessment,
    summarizer: Handler = summarize,
) -> AgentRouter[ToolRequest, ToolResult]:
    return AgentRouter(
        {
            AgentAction.BUILD_LESSON: lesson,
            AgentAction.CHECK_HOMEWORK: checker,
            AgentAction.GIVE_HINT: coach,
            AgentAction.BUILD_ASSESSMENT: examiner,
            AgentAction.SUMMARIZE_LESSON: summarizer,
        }
    )
