"""Checks a pupil's photographed or typed homework against the bank's reference solutions.

The model reads the work, compares it with the reference and scores every task on the
EGE scale; the code fixes the maximum per exam line and keeps verdicts consistent with
points. The result is a draft: the teacher approves it.
"""

import json
import re
from collections.abc import Mapping, Sequence
from importlib.resources import files
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from prepa.agents.contracts import ImageInput, VisionLLM
from prepa.agents.runtime import AgentResponseError
from prepa.schemas.content import Contract
from prepa.schemas.tutoring import TaskCard

Verdict = Literal["correct", "partially_correct", "incorrect", "not_attempted", "unreadable"]
Part = Literal["short", "extended"]

# Maximum primary score per line of the EGE physics exam (FIPI specification, 2026).
MAX_POINTS: dict[int, int] = {
    **dict.fromkeys((1, 2, 3, 4, 7, 8, 11, 12, 13, 16, 19, 20), 1),
    **dict.fromkeys((5, 6, 9, 10, 14, 15, 17, 18), 2),
    21: 3,
    22: 2,
    23: 2,
    24: 3,
    25: 3,
    26: 4,
}
# Line 26 is the only one that asks to justify the laws; the bank keeps the wording.
JUSTIFY = re.compile(r"[Оо]боснуйте\s+(?:их\s+)?примен", re.IGNORECASE)


def exam_line(task: TaskCard, lines: Mapping[str, int]) -> int | None:
    """Known exam line of a bank task: FIPI cards by ID, other line-26 tasks by wording."""
    line = lines.get(task.id)
    if line in MAX_POINTS:
        return line
    return 26 if JUSTIFY.search(task.statement) else None


class StepIssue(Contract):
    where: Annotated[str, Field(min_length=1, max_length=400)]
    problem: Annotated[str, Field(min_length=1, max_length=800)]
    fix: Annotated[str, Field(max_length=800)] = ""


class TaskCheck(Contract):
    task_id: Annotated[str, Field(min_length=1, max_length=100)]
    pages: Annotated[tuple[Annotated[int, Field(ge=1, le=20)], ...], Field(max_length=20)] = ()
    transcription: Annotated[str, Field(max_length=4000)] = ""
    student_answer: Annotated[str, Field(max_length=400)] = ""
    part: Part
    verdict: Verdict
    points: Annotated[int, Field(ge=0, le=4)]
    max_points: Annotated[int, Field(ge=1, le=4)]
    issues: Annotated[tuple[StepIssue, ...], Field(max_length=8)] = ()
    comment: Annotated[str, Field(max_length=800)] = ""


class HomeworkCheck(Contract):
    tasks: Annotated[tuple[TaskCheck, ...], Field(min_length=1, max_length=20)]
    legibility: Literal["good", "partial", "poor"]
    summary: Annotated[str, Field(max_length=1000)] = ""
    unmatched_work: Annotated[str, Field(max_length=1000)] = ""


def settle(task: TaskCheck, line: int | None) -> TaskCheck:
    """Apply the known scale and make the verdict follow the points."""
    part: Part = task.part if line is None else ("short" if line <= 20 else "extended")
    top = task.max_points if line is None else MAX_POINTS[line]
    if line is None and part == "short":
        top = min(top, 2)
    points = 0 if task.verdict in ("not_attempted", "unreadable") else min(task.points, top)
    verdict: Verdict = task.verdict
    if verdict not in ("not_attempted", "unreadable"):
        verdict = "correct" if points == top else "partially_correct" if points else "incorrect"
    return task.model_copy(
        update={"part": part, "max_points": top, "points": points, "verdict": verdict}
    )


class HomeworkChecker:
    def __init__(self, llm: VisionLLM) -> None:
        self.llm = llm
        self.prompt = files(__package__).joinpath("prompt.md").read_text(encoding="utf-8")

    async def check(
        self,
        tasks: Sequence[TaskCard],
        work: str,
        images: Sequence[ImageInput],
        lines: Mapping[str, int] | None = None,
    ) -> HomeworkCheck:
        if not tasks:
            raise ValueError("Нет условий задач для проверки")
        if not work.strip() and not images:
            raise ValueError("Нет решения для проверки")
        known = {t.id: exam_line(t, lines or {}) for t in tasks}
        payload = {
            "tasks": [
                {
                    "number": number,
                    "task_id": t.id,
                    "exam_line": known[t.id],
                    "max_points": MAX_POINTS.get(known[t.id] or 0),
                    "statement": t.statement.strip(),
                    "reference": t.solution.strip(),
                }
                for number, t in enumerate(tasks, 1)
            ],
            "typed_work": work.strip(),
            "pages": len(images),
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
        checked = sorted(result.tasks, key=lambda t: order[t.task_id])
        return result.model_copy(
            update={"tasks": tuple(settle(t, known[t.task_id]) for t in checked)}
        )


LABELS = {
    "correct": "верно",
    "partially_correct": "частично верно",
    "incorrect": "неверно",
    "not_attempted": "решения нет",
    "unreadable": "не удалось прочитать",
}


def points_word(value: int) -> str:
    return (
        "балл"
        if value % 10 == 1 and value % 100 != 11
        else ("балла" if value % 10 in (2, 3, 4) and value % 100 not in (12, 13, 14) else "баллов")
    )


def feedback(check: HomeworkCheck, limit: int = 4000) -> str:
    """Pupil-facing text; the teacher sees it first and may approve it unchanged."""

    solved = sum(t.verdict == "correct" for t in check.tasks)
    scored = sum(t.points for t in check.tasks)
    top = sum(t.max_points for t in check.tasks)
    lines = [
        f"Проверка ДЗ: {scored} из {top} {points_word(top)} по критериям ЕГЭ, "
        f"полностью верно {solved} из {len(check.tasks)}."
    ]
    if check.legibility == "poor":
        lines.append("Часть записей на фото читается плохо — пришли, пожалуйста, фото чётче.")
    for number, task in enumerate(check.tasks, 1):
        kind = "краткий ответ" if task.part == "short" else "развёрнутое решение"
        lines.append("")
        lines.append(
            f"Задача {number} ({kind}): {task.points} из {task.max_points} — "
            f"{LABELS[task.verdict]}."
        )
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
