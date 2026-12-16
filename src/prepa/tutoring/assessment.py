"""Build a test from topics explicitly marked as covered in the teacher-approved profile."""

import asyncio
import re
from collections.abc import Iterator
from itertools import cycle, zip_longest

from prepa.schemas.tutoring import TaskCard, ToolRequest, ToolResult
from prepa.tutoring.catalog import BankDocuments, Card, LocalCatalog
from prepa.tutoring.homework import HOMEWORK_PRACTICE

_STATUS = re.compile(
    r"(пройдено|пройденные темы|разобрали|изучено|не пройдено|в процессе)\s*:\s*(.+)", re.I
)
_PROFILE_ROW = re.compile(
    r"-\s*([0-9]+(?:\.[0-9]+)+)\.\s+.+?\s+[—–-]\s+\*\*(Пройдено|Не пройдено|В процессе)\*\*", re.I
)


def last_lesson_topics(journal: list[str]) -> str:
    """Read only the explicitly labelled header of the most recently confirmed note."""
    for entry in reversed(journal):
        header, _, body = entry.partition("\n")
        if header.startswith(("Контекст · ", "Проверка ДЗ · ")):
            continue
        if match := re.fullmatch(r"Темы занятия:\s*(.{1,6000})", body.partition("\n")[0], re.I):
            return match[1]
        break
    return ""


def _topic_groups(
    context: str, recent_hint: str, catalog: LocalCatalog
) -> tuple[dict[str, str], set[str]]:
    requested: list[tuple[str, bool]] = []
    confirmed_lines: list[str] = []
    practiced: list[str] = []
    for line in context.splitlines():
        if match := _STATUS.fullmatch(line.strip()):
            covered = match[1].casefold() not in ("не пройдено", "в процессе")
            requested.append((match[2], covered))
            if covered:
                confirmed_lines.append(match[2])
        elif match := _PROFILE_ROW.fullmatch(line.strip()):
            requested.append((match[1], match[2].casefold() == "пройдено"))
        elif line.startswith(HOMEWORK_PRACTICE):
            practiced.append(line.removeprefix(HOMEWORK_PRACTICE).strip())
    if not practiced and not any(covered for _, covered in requested):
        return {}, set()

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

    def resolve(text: str) -> Iterator[str]:
        for raw in text.split(";"):
            entry = raw.strip().rstrip(".")
            # Some complete catalogue labels contain commas themselves.
            for item in [entry] if entry.casefold() in names else entry.split(","):
                item = item.strip()
                if item in codes:
                    yield item
                elif len(matches := names.get(item.casefold(), set())) == 1:
                    yield next(iter(matches))

    status = {code: covered for entry, covered in requested for code in resolve(entry)}
    for code in practiced:
        if code in codes and not any(
            not covered and (code == other or code.startswith(other + "."))
            for other, covered in status.items()
        ):
            status.setdefault(code, True)
    # A broad topic would expand into an explicitly excluded subtopic.
    excluded = [code for code, covered in status.items() if not covered]
    topics = {
        code: codes[code]
        for code, covered in status.items()
        if covered and not any(child.startswith(code + ".") for child in excluded)
    }
    # The summarizer appends newly confirmed topic lines in lesson order. A single
    # list or a syllabus status table alone gives no evidence of recency.
    if not recent_hint and len(confirmed_lines) > 1:
        recent_hint = confirmed_lines[-1]
    recent: set[str] = set()
    for hint in resolve(recent_hint):
        for code in tuple(topics):
            if code == hint or code.startswith(hint + "."):
                recent.add(code)
            elif hint.startswith(code + "."):
                # A specific recent subtopic of an approved broad topic is in scope.
                topics[hint] = codes[hint]
                recent.add(hint)
    return topics, recent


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

    def add(self, card: Card) -> None:
        self.ids.add(card.id)
        self.bodies.add(" ".join(card.statement.split()))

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
        topics, recent = _topic_groups(request.student_context, request.recent_topics, self.catalog)
        pools = {code: self.catalog.candidates(code) for code in topics}
        issued = _IssuedCards(set(request.task_ids), request.tasks)

        def available(
            codes: list[str], skip: _IssuedCards | None = None
        ) -> Iterator[tuple[str, Card]]:
            for row in zip_longest(*(pools[code] for code in codes)):
                for code, card in zip(codes, row, strict=True):
                    if (
                        card
                        and not (skip and skip.contains(card.id, card.statement))
                        and not issued.contains(card.id, card.statement)
                    ):
                        yield code, card

        recent_bank = _IssuedCards(set(), ())
        for code in recent:
            for card in pools[code]:
                recent_bank.add(card)
        new_cards = available([code for code in topics if code in recent])
        # Broad, older topics may contain the exact same cards as their recent child.
        review = available([code for code in topics if code not in recent], recent_bank)
        chosen: list[Card] = []
        selected_topics: dict[str, str] = {}
        # Recent / review / recent supplies ten new-topic and five cumulative tasks
        # in a normal test of fifteen; a sparse pool gives its unused slots to the other.
        for preferred, other in cycle(
            ((new_cards, review), (review, new_cards), (new_cards, review))
        ):
            item = next(preferred, None) or next(other, None)
            if item is None:
                break
            code, card = item
            issued.add(card)
            chosen.append(card)
            selected_topics[code] = topics[code]
            if len(chosen) == request.lesson_count:
                break
        return ", ".join(selected_topics.values()) or next(iter(topics.values()), ""), tuple(chosen)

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
