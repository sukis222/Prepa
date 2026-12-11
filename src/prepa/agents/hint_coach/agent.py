"""One guiding hint for a pupil stuck on an assigned task.

The model sees the reference solution so that its hint leads to correct physics; the
code then makes sure the hint does not carry the final answer. A leaking hint is asked
again once and otherwise replaced by a safe generic one.
"""

import json
import re
from collections.abc import Sequence
from importlib.resources import files
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from prepa.agents.contracts import ImageInput, VisionLLM
from prepa.agents.runtime import AgentResponseError
from prepa.schemas.content import Contract
from prepa.schemas.tutoring import PastHint, TaskCard

SAFE_HINT = (
    "Выпиши, что дано и что нужно найти, и нарисуй схему. Подумай, какое явление здесь "
    "происходит и какой закон связывает известные величины с искомой."
)
NUMBER = re.compile(r"(?<![\w.,])\d+(?:[.,]\d+)?(?![\w])")
ANSWER = re.compile(r"Ответ\s*[:.]?(.*)", re.IGNORECASE | re.DOTALL)
# «задача 3», «№3», «задании 12» name a task on the sheet, not a value.
TASK_REFERENCE = re.compile(r"(?:задач\w*|задани\w*|номер\w*|№)\s*№?\s*\d+", re.IGNORECASE)
CLARIFY = "Напиши номер задачи из листа ДЗ и на каком шаге ты застрял — тогда подскажу."


class HintReply(Contract):
    action: Literal["hint", "clarify"]
    task_id: Annotated[str, Field(max_length=100)] = ""
    level: Annotated[int, Field(ge=1, le=5)] = 1
    text: Annotated[str, Field(min_length=1, max_length=700)]


def plain(tex: str) -> str:
    """LaTeX numbers as written by hand: 2{,}5 → 2,5; thin spaces and groups removed."""
    tex = tex.replace("{,}", ",").replace("{.}", ".")
    return re.sub(r"\\[,;:! ]|[{}$]", " ", tex)


def numbers(text: str) -> set[float]:
    found = set()
    for match in NUMBER.findall(plain(text)):
        try:
            found.add(float(match.replace(",", ".")))
        except ValueError:  # pragma: no cover - the pattern only matches numbers
            continue
    return found


def answer_numbers(task: TaskCard) -> set[float]:
    """Numbers of the final answer that the statement itself does not contain."""
    match = ANSWER.search(task.solution)
    if not match:
        return set()
    return numbers(match[1]) - numbers(task.statement)


def leaks(text: str, task: TaskCard | None, tasks: Sequence[TaskCard]) -> bool:
    """A hint leaks when it says «Ответ» or names a number of the task's final answer.

    Without a known task every answer of the assignment is guarded.
    """
    if re.search(r"\bответ\s*:", text, re.IGNORECASE):
        return True
    targets = [task] if task else list(tasks)
    forbidden = set().union(*(answer_numbers(t) for t in targets)) if targets else set()
    return bool(numbers(TASK_REFERENCE.sub(" ", text)) & forbidden)


class HintCoach:
    def __init__(self, llm: VisionLLM) -> None:
        self.llm = llm
        self.prompt = files(__package__).joinpath("prompt.md").read_text(encoding="utf-8")

    async def _ask(self, payload: dict[str, object], images: Sequence[ImageInput]) -> HintReply:
        raw = await self.llm.generate(
            system_prompt=self.prompt,
            user_prompt=json.dumps(payload, ensure_ascii=False),
            response_schema=HintReply.model_json_schema(),
            images=images,
        )
        try:
            return (
                HintReply.model_validate_json(raw)
                if isinstance(raw, str)
                else HintReply.model_validate(raw)
            )
        except ValidationError:
            raise AgentResponseError("hint does not match the schema") from None

    async def hint(
        self,
        tasks: Sequence[TaskCard],
        question: str,
        previous: Sequence[PastHint] = (),
        images: Sequence[ImageInput] = (),
        max_level: int = 3,
    ) -> HintReply:
        if not tasks:
            raise ValueError("Нет условий задач для подсказки")
        if not question.strip() and not images:
            raise ValueError("Нет вопроса ученика")
        by_id = {t.id: t for t in tasks}
        payload: dict[str, object] = {
            "tasks": [
                {
                    "number": number,
                    "task_id": t.id,
                    "statement": t.statement.strip(),
                    "reference": t.solution.strip(),
                    "hints_given": [h.text for h in previous if h.task_id == t.id],
                }
                for number, t in enumerate(tasks, 1)
            ],
            "question": question.strip(),
            "max_level": max_level,
        }
        reply = await self._ask(payload, images)
        for attempt in range(2):
            if reply.action == "hint" and reply.task_id not in by_id:
                raise AgentResponseError("hint names an unknown task")
            task = by_id.get(reply.task_id)
            # A clarifying question names tasks by number; only «Ответ:» counts there.
            guarded = () if reply.action == "clarify" else tasks
            if not leaks(reply.text, task, guarded):
                level = 1 + sum(h.task_id == reply.task_id for h in previous)
                return reply.model_copy(update={"level": level}) if task else reply
            if attempt == 0:
                payload["rejected_hint"] = (
                    reply.text + " — эта подсказка раскрывала ответ. Дай другую наводку "
                    "той же ступени без чисел ответа и без итоговой формулы."
                )
                reply = await self._ask(payload, images)
        if reply.task_id not in by_id:
            return HintReply(action="clarify", text=CLARIFY)
        level = 1 + sum(h.task_id == reply.task_id for h in previous)
        return HintReply(action="hint", task_id=reply.task_id, level=level, text=SAFE_HINT)
