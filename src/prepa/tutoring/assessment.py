"""Build a test from topics explicitly marked as covered in the teacher-approved profile."""

import asyncio
import re
from itertools import zip_longest

from prepa.schemas.tutoring import TaskCard, ToolRequest, ToolResult
from prepa.tutoring.catalog import BankDocuments, Card, LocalCatalog

_STATUS = re.compile(
    r"(пройдено|пройденные темы|разобрали|изучено|не пройдено|в процессе)\s*:\s*(.+)", re.I
)
_PROFILE_ROW = re.compile(
    r"-\s*([0-9]+(?:\.[0-9]+)+)\.\s+.+?\s+[—–-]\s+\*\*(Пройдено|Не пройдено|В процессе)\*\*", re.I
)


def _covered_topics(context: str, catalog: LocalCatalog) -> dict[str, str]:
    # Compare complete catalogue labels or codes. A future intention or a quoted
    # name in free-form notes is insufficient evidence to include a topic.
    requested: list[tuple[str, bool]] = []
    for line in context.splitlines():
        if match := _STATUS.fullmatch(line.strip()):
            covered = match[1].casefold() not in ("не пройдено", "в процессе")
            requested.extend((s.strip().rstrip("."), covered) for s in match[2].split(";"))
        elif match := _PROFILE_ROW.fullmatch(line.strip()):
            requested.append((match[1], match[2].casefold() == "пройдено"))
    if not any(covered for _, covered in requested):
        return {}

    names: dict[str, set[str]] = {}
    codes: dict[str, str] = {}
    for title, path in catalog.topics():
        if path.parent.name != "topics":
            continue
        code, _, hierarchy = title.partition(" ")
        parts = code.split(".")
        for depth, label in enumerate(hierarchy.split("/"), 1):
            partial = ".".join(parts[:depth])
            label = label.strip()
            if label:
                codes[partial] = label
                names.setdefault(label.casefold(), set()).add(partial)

    status: dict[str, bool] = {}
    for entry, covered in requested:
        # Some catalogue labels contain commas themselves.
        items = [entry] if entry.casefold() in names else entry.split(",")
        for item in items:
            item = item.strip()
            if item in codes:
                status[item] = covered
            elif len(matches := names.get(item.casefold(), set())) == 1:
                code = next(iter(matches))
                status[code] = covered
    # A parent code includes all its children in LocalCatalog. If any child was
    # explicitly ruled out, select only explicitly covered subtopics.
    excluded = [code for code, covered in status.items() if not covered]
    return {
        code: codes[code]
        for code, covered in status.items()
        if covered and not any(child.startswith(code + ".") for child in excluded)
    }


class _IssuedCards:
    """Match bank IDs and question bodies, including old records with a bank heading."""

    def __init__(self, task_ids: set[str], tasks: tuple[TaskCard, ...]):
        self.ids = task_ids | {task.id for task in tasks}
        self.bodies: set[str] = set()
        self.legacy: list[str] = []
        for task in tasks:
            # LocalCatalog keeps the bank intro up to its first standalone BankTask.
            # The shipped banks end that intro with a "% Source ..." comment.
            body = re.split(r"(?m)^% Source [^\n]+\n", task.statement, maxsplit=1)[-1]
            self.bodies.add(" ".join(body.split()))
            if body == task.statement and "\n" in body:
                # Earlier lesson records with a custom bank intro have no source
                # comment. Preserve line boundaries to avoid matching partial words.
                self.legacy.append("\n".join(" ".join(line.split()) for line in body.splitlines()))

    def contains(self, task_id: str, statement: str) -> bool:
        if task_id in self.ids or " ".join(statement.split()) in self.bodies:
            return True
        lines = "\n".join(" ".join(line.split()) for line in statement.strip().splitlines())
        return any(old.rstrip().endswith("\n" + lines) for old in self.legacy)


def overlaps_issued(result: ToolResult, task_ids: set[str], tasks: tuple[TaskCard, ...]) -> bool:
    """Recheck a prepared assessment immediately before assigning it to its pupil."""
    issued = _IssuedCards(task_ids, tasks)
    return bool(issued.ids.intersection(result.lesson_ids)) or any(
        issued.contains(card.id, card.statement) for card in result.lesson_tasks
    )


class AssessmentBuilder:
    def __init__(self, catalog: LocalCatalog, documents: BankDocuments):
        self.catalog, self.documents = catalog, documents

    def _select(self, request: ToolRequest) -> tuple[str, tuple[Card, ...]]:
        topics = _covered_topics(request.student_context, self.catalog)
        chosen: list[Card] = []
        selected_topics: dict[str, str] = {}
        issued = _IssuedCards(set(request.task_ids), request.tasks)
        pools = [self.catalog.candidates(code) for code in topics]
        for row in zip_longest(*pools):
            for code, card in zip(topics, row, strict=True):
                if card is None:
                    continue
                if issued.contains(card.id, card.statement):
                    continue
                issued.ids.add(card.id)
                issued.bodies.add(" ".join(card.statement.split()))
                chosen.append(card)
                selected_topics[code] = topics[code]
                if len(chosen) == request.lesson_count:
                    return ", ".join(selected_topics.values()), tuple(chosen)
        return next(iter(topics.values()), ""), tuple(chosen)

    async def __call__(self, request: ToolRequest) -> ToolResult:
        topic, cards = await asyncio.to_thread(self._select, request)
        if not topic:
            return ToolResult(
                text="Уточните подтверждённый контекст ученика. Добавьте отдельную строку "
                "«Пройдено: код или название темы из /topics»."
            )
        if len(cards) < request.lesson_count:
            return ToolResult(
                text=f"По пройденным темам доступно {len(cards)} новых уникальных задач "
                f"из {request.lesson_count} запрошенных. Уточните пройденные темы или количество."
            )
        files = await self.documents.render(request.request_id, topic, cards, (), assessment=True)
        return ToolResult(
            text=f"Проверочная. Количество задач: {len(cards)}. Темы: {topic}.",
            files=files,
            lesson_ids=tuple(card.id for card in cards),
            lesson_tasks=tuple(
                TaskCard(id=c.id, statement=c.statement, solution=c.solution) for c in cards
            ),
        )
