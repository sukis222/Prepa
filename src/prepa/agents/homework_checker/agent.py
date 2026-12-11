"""Checks a pupil's photographed or typed homework against the bank's reference solutions.

The model reads the work and compares it with the reference; the code validates that
every task got exactly one verdict. The result is a draft: the teacher approves it.
"""

import json
from collections.abc import Sequence
from importlib.resources import files
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from prepa.agents.contracts import ImageInput, VisionLLM
from prepa.agents.runtime import AgentResponseError
from prepa.schemas.content import Contract
from prepa.schemas.tutoring import TaskCard

Verdict = Literal["correct", "partially_correct", "incorrect", "not_attempted", "unreadable"]


class StepIssue(Contract):
    where: Annotated[str, Field(min_length=1, max_length=400)]
    problem: Annotated[str, Field(min_length=1, max_length=800)]
    fix: Annotated[str, Field(max_length=800)] = ""


class TaskCheck(Contract):
    task_id: Annotated[str, Field(min_length=1, max_length=100)]
    transcription: Annotated[str, Field(max_length=3000)] = ""
    student_answer: Annotated[str, Field(max_length=400)] = ""
    verdict: Verdict
    issues: Annotated[tuple[StepIssue, ...], Field(max_length=8)] = ()
    comment: Annotated[str, Field(max_length=800)] = ""


class HomeworkCheck(Contract):
    tasks: Annotated[tuple[TaskCheck, ...], Field(min_length=1, max_length=20)]
    legibility: Literal["good", "partial", "poor"]
    summary: Annotated[str, Field(max_length=1000)] = ""
    unmatched_work: Annotated[str, Field(max_length=1000)] = ""


class HomeworkChecker:
    def __init__(self, llm: VisionLLM) -> None:
        self.llm = llm
        self.prompt = files(__package__).joinpath("prompt.md").read_text(encoding="utf-8")

    async def check(
        self, tasks: Sequence[TaskCard], work: str, images: Sequence[ImageInput]
    ) -> HomeworkCheck:
        if not tasks:
            raise ValueError("Нет условий задач для проверки")
        if not work.strip() and not images:
            raise ValueError("Нет решения для проверки")
        payload = {
            "tasks": [
                {"task_id": t.id, "statement": t.statement.strip(), "reference": t.solution.strip()}
                for t in tasks
            ],
            "typed_work": work.strip(),
            "photos": len(images),
        }
        raw = await self.llm.generate(
            system_prompt=self.prompt,
            user_prompt=json.dumps(payload, ensure_ascii=False),
            response_schema=HomeworkCheck.model_json_schema(),
            images=images,
        )
        try:
            result = (
                HomeworkCheck.model_validate_json(raw)
                if isinstance(raw, str)
                else HomeworkCheck.model_validate(raw)
            )
        except ValidationError:
            raise AgentResponseError("homework check does not match the schema") from None
        expected = [t.id for t in tasks]
        returned = [t.task_id for t in result.tasks]
        if sorted(returned) != sorted(expected):
            raise AgentResponseError("homework check must answer every task exactly once")
        order = {task_id: index for index, task_id in enumerate(expected)}
        return result.model_copy(
            update={"tasks": tuple(sorted(result.tasks, key=lambda t: order[t.task_id]))}
        )


LABELS = {
    "correct": "верно",
    "partially_correct": "частично верно",
    "incorrect": "неверно",
    "not_attempted": "решения нет",
    "unreadable": "не удалось прочитать",
}


def feedback(check: HomeworkCheck, limit: int = 4000) -> str:
    """Pupil-facing text; the teacher sees it first and may approve it unchanged."""

    solved = sum(t.verdict == "correct" for t in check.tasks)
    lines = [f"Проверка ДЗ: верно {solved} из {len(check.tasks)}."]
    if check.legibility == "poor":
        lines.append("Часть записей на фото читается плохо — пришли, пожалуйста, фото чётче.")
    for number, task in enumerate(check.tasks, 1):
        lines.append("")
        lines.append(f"Задача {number}: {LABELS[task.verdict]}.")
        if task.student_answer:
            lines.append(f"Твой ответ: {task.student_answer}")
        lines.extend(
            f"— {issue.where}: {issue.problem}" + (f" {issue.fix}" if issue.fix else "")
            for issue in task.issues
        )
        if task.comment:
            lines.append(task.comment)
    if check.summary:
        lines.extend(["", check.summary])
    result = "\n".join(lines)
    return result if len(result) <= limit else result[: limit - 1].rstrip() + "…"
