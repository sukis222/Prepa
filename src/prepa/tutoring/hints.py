"""GIVE_HINT tool: pupil's question → one hint, at most ``task_limit`` per task."""

import re

from prepa.agents.hint_coach import HintCoach
from prepa.agents.runtime import AgentResponseError
from prepa.llm import LLMError
from prepa.schemas.tutoring import ToolRequest, ToolResult
from prepa.tutoring.tools import hint as generic_hint

NUMBERED = re.compile(
    r"(?:задач\w*|задани\w*|номер|№)\s*№?\s*(\d{1,2})|^\s*(\d{1,2})\s*[).:]", re.I
)


def named_task(question: str, count: int) -> int | None:
    """1-based task number the pupil wrote explicitly, if it exists on the sheet."""
    match = NUMBERED.search(question)
    if not match:
        return None
    number = int(match[1] or match[2])
    return number if 1 <= number <= count else None


def exhausted(limit: int, number: int) -> ToolResult:
    return ToolResult(
        text=f"К задаче {number} ты уже получил все подсказки ({limit}) — дальше не подсказываю, "
        "чтобы не решить её за тебя. Попробуй довести решение сам и сдай работу через "
        "/submit: преподаватель разберёт, где ошибка."
    )


class HintTool:
    def __init__(self, coach: HintCoach | None, task_limit: int = 3) -> None:
        self.coach = coach
        self.task_limit = task_limit

    def given(self, request: ToolRequest, task_id: str) -> int:
        return sum(h.task_id == task_id for h in request.previous_hints)

    async def __call__(self, request: ToolRequest) -> ToolResult:
        if self.coach is None or not request.tasks:
            return await generic_hint(request)
        number = named_task(request.work, len(request.tasks))
        if number and self.given(request, request.tasks[number - 1].id) >= self.task_limit:
            return exhausted(self.task_limit, number)
        try:
            reply = await self.coach.hint(
                request.tasks, request.work, request.previous_hints, max_level=self.task_limit
            )
        except (AgentResponseError, LLMError, TimeoutError, ValueError):
            return await generic_hint(request)
        if reply.action == "clarify":
            return ToolResult(text=reply.text)
        index = next(i for i, t in enumerate(request.tasks, 1) if t.id == reply.task_id)
        if self.given(request, reply.task_id) >= self.task_limit:
            return exhausted(self.task_limit, index)
        return ToolResult(
            text=f"Подсказка {reply.level} из {self.task_limit} к задаче {index}:\n{reply.text}",
            task_ids=(reply.task_id,),
        )
