"""Composition root for independently replaceable agents; stubs never invent grades."""

import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from prepa.agents.orchestrator.router import AgentAction, AgentRouter
from prepa.schemas.tutoring import ToolRequest, ToolResult
from prepa.tutoring.assessment import AssessmentBuilder
from prepa.tutoring.catalog import BankDocuments, LocalCatalog
from prepa.tutoring.summary import TutorSummarizer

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


def build_router(
    lesson: Handler,
    *,
    checker: Handler = check_homework,
    coach: Handler = hint,
    examiner: Handler | None = None,
    summarizer: Handler | None = None,
) -> AgentRouter[ToolRequest, ToolResult]:
    if examiner is None:
        root = Path(os.environ.get("KNOWLEDGE_ROOT", "."))
        examiner = AssessmentBuilder(
            LocalCatalog(root),
            BankDocuments(root, engine=os.environ.get("LATEX_ENGINE", "xelatex")),
        )
    return AgentRouter(
        {
            AgentAction.BUILD_LESSON: lesson,
            AgentAction.CHECK_HOMEWORK: checker,
            AgentAction.GIVE_HINT: coach,
            AgentAction.BUILD_ASSESSMENT: examiner,
            AgentAction.SUMMARIZE_LESSON: summarizer or TutorSummarizer(),
        }
    )
