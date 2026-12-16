"""Read the manually maintained local catalogue; no website fetches or generated tasks."""

import asyncio
import base64
import hashlib
import random
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from itertools import chain, zip_longest
from pathlib import Path
from typing import Literal, Protocol

from prepa.documents.latex import LatexDocuments, escape_text
from prepa.schemas.tutoring import StoredFile, TaskCard, ToolRequest, ToolResult
from prepa.task_bank.search import words

ExamPart = Literal[1, 2]
EXAM_PART_TITLES: dict[ExamPart, str] = {1: "Первая часть ЕГЭ", 2: "Вторая часть ЕГЭ"}
THERMODYNAMICS = "2-thermal"
THERMODYNAMICS_TITLE = "Термодинамика"
THERMODYNAMIC_NUMBERS = (8, 23, 24)
THERMODYNAMIC_SUBTOPICS = ("2.6", *(f"2.{number}" for number in range(8, 14)))
TOPIC_OVERVIEWS: dict[str, tuple[str, tuple[str, ...]]] = {
    THERMODYNAMICS: (THERMODYNAMICS_TITLE, THERMODYNAMIC_SUBTOPICS),
    "3-electrostatics": ("Электростатика", tuple(f"3.{number}" for number in range(1, 8))),
    "3-magnetism": ("Магнетизм", tuple(f"3.{number}" for number in range(17, 21))),
}
# Associations based on the chapter headings and numbered tasks in knowledge/README.md.
CHAPTER_EXAM_NUMBERS: dict[str, tuple[int, ...]] = {
    "1": (1, 2, 3, 4, 5, 6, 22, 26),
    "2": (7, 8, 9, 10, 23, 24),
    "3": (11, 12, 14, 15, 21, 25),
    "4": (13,),
    "6": (16, 17),
    "7": (19, 20),
}
_RUSSIAN_ENDING = re.compile(
    r"^([а-я]{3,}?)(?:иями|ями|ами|ого|ему|ому|ыми|ими|ией|ием|иях|"
    r"ая|яя|ое|ее|ые|ие|ий|ый|ой|ую|юю|ей|ом|ем|ам|ям|ах|ях|"
    r"ов|ев|ия|ию|ии|а|я|ы|и|е|у|ю)$"
)
_EXAM_NUMBER = re.compile(
    r"(?:\bегэ\s*№?\s*|\bзадани(?:е|я|ю|ем|и)\s+(?:егэ\s*)?№?\s*|№\s*)"
    r"(\d{1,2})\b(?!\.\d)"
    r"|(?<![\d.])(\d{1,2})(?:\s*[-–](?:го|ое|е|му|м))?\s+"
    r"задани(?:е|я|ю|ем|и)\s+егэ\b",
    re.IGNORECASE,
)


def topic_terms(text: str) -> tuple[str, ...]:
    """Normalize common Russian noun and adjective forms in catalog labels."""
    tokens = words(text)
    if tokens and tokens[0] in ("тема", "тему", "темы", "теме", "темам"):
        tokens.pop(0)
    return tuple(
        match[1] if (match := _RUSSIAN_ENDING.fullmatch(token)) else token for token in tokens
    )


def exam_topic_numbers(query: str) -> tuple[int, ...]:
    """Extract explicitly named exam numbers, in order, from a request or topic label."""
    numbers = (int(match[1] or match[2]) for match in _EXAM_NUMBER.finditer(query))
    return tuple(dict.fromkeys(numbers))


def exam_topic_number(query: str) -> int | None:
    numbers = exam_topic_numbers(query)
    return numbers[0] if len(numbers) == 1 else None


def full_exam_part(topic: str) -> ExamPart | None:
    topic = topic.strip().casefold()
    return next(
        (part for part, title in EXAM_PART_TITLES.items() if topic == title.casefold()), None
    )


def exam_numbers(part: ExamPart) -> range:
    return range(1, 21) if part == 1 else range(21, 27)


def _task_code(path: Path) -> str:
    return path.stem.removeprefix("task-").replace("-", ".")


def _code_matches(code: str, prefix: str) -> bool:
    return code == prefix or code.startswith(prefix + ".")


def is_broad_topic(code: str) -> bool:
    return code.isdecimal() or code in TOPIC_OVERVIEWS


def _exam_bank_number(path: Path) -> int | None:
    if path.parent.name == "fipi-physics" and (match := re.fullmatch(r"task-(\d{2})", path.stem)):
        return int(match[1])
    return None


@dataclass(frozen=True)
class Card:
    id: str
    statement: str
    solution: str
    directory: Path
    intro: str = ""
    exam_number: int | None = None


def group(text: str, start: int) -> tuple[str, int]:
    """Balanced TeX group, respecting escaped braces and line comments."""
    while start < len(text) and text[start].isspace():
        start += 1
    if start >= len(text) or text[start] != "{":
        raise ValueError("Повреждена карточка в локальном банке")
    begin, depth, i = start + 1, 1, start + 1
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "%":
            end = text.find("\n", i)
            i = len(text) if end < 0 else end + 1
            continue
        depth += (char == "{") - (char == "}")
        if depth == 0:
            return text[begin:i], i + 1
        i += 1
    raise ValueError("Незакрытая карточка в локальном банке")


class LocalCatalog:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.index = self.root / "knowledge/README.md"

    def topics(self) -> list[tuple[str, Path]]:
        result = []
        parents: dict[str, str] = {}
        for line in self.index.read_text(encoding="utf-8").splitlines():
            title = re.match(r"\s*-\s+(\d+(?:\.\d+)*)\.\s+(.+?)(?: —|$)", line)
            prefix = ""
            if title:
                code, label = title.groups()
                parents[code] = re.sub(r"\([^)]*\)", "", label).strip()
                bits = code.split(".")
                prefix = (
                    code
                    + " "
                    + " / ".join(
                        parents.get(".".join(bits[:n]), "") for n in range(1, len(bits) + 1)
                    )
                )
            for target in re.findall(r"\]\(([^)]+/task-[^)]+\.tex)\)", line):
                path = (self.index.parent / target).resolve()
                if path.is_relative_to(self.root / "output") and path.is_file():
                    result.append((prefix or re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", line), path))
        return result

    def candidates(self, query: str, exam_part: int | None = None) -> tuple[Card, ...]:
        return self._read_cards(self._paths(query, exam_part))

    def _paths(
        self, query: str, exam_part: int | None, *, include_chapter_exam: bool = False
    ) -> list[Path]:
        query = query.casefold().strip()
        aliases = {
            "гидравлик": "давлен",
            "гидромеханик": "жидкост",
            "гидростатик": "жидкост",
            "кинематик": "движен",
            "термодинамик": "термодинамик",
        }
        terms = set(topic_terms(query))
        alias = aliases.get(next(iter(terms)), "") if len(terms) == 1 else ""
        literal_words = re.findall(r"[а-яёa-z0-9.]+", query)

        def matches(title: str) -> bool:
            title = title.casefold()
            return bool(terms) and (
                bool(alias and alias in title)
                or terms <= set(topic_terms(title))
                or all(word in title for word in literal_words)
            )

        entries = self.topics()
        exam = exam_topic_number(query)
        if query in TOPIC_OVERVIEWS:
            _, subtopics = TOPIC_OVERVIEWS[query]
            mapped_numbers = THERMODYNAMIC_NUMBERS if query == THERMODYNAMICS else ()
            numbers = {
                f"task-{number:02}"
                for number in mapped_numbers
                if exam_part in (None, 1 if number <= 20 else 2)
            }
            paths = [
                path
                for _, path in entries
                if (path.parent.name == "fipi-physics" and path.stem in numbers)
                or (
                    exam_part is None
                    and path.parent.name == "topics"
                    and any(_code_matches(_task_code(path), prefix) for prefix in subtopics)
                )
            ]
        elif exam_part is not None:
            paths = []
            for title, path in entries:
                index = _exam_bank_number(path)
                if index is None or (1 if index <= 20 else 2) != exam_part:
                    continue
                if (
                    (exam is not None and index == exam)
                    or query == "егэ"
                    or (exam is None and matches(title))
                ):
                    paths.append(path)
        elif exam is not None:
            target = self.root / "output/fipi-physics" / f"task-{exam:02}.tex"
            paths = [path for _, path in entries if path == target]
        elif re.fullmatch(r"\d+(?:\.\d+)*", query):
            chapter_numbers = CHAPTER_EXAM_NUMBERS.get(query, ()) if include_chapter_exam else ()
            paths = [
                path
                for _, path in entries
                if (path.parent.name == "topics" and _code_matches(_task_code(path), query))
                or _exam_bank_number(path) in chapter_numbers
            ]
        else:
            paths = [path for title, path in entries if matches(title)]
        if not paths:
            raise ValueError("Тема не найдена в ручном каталоге. /topics — доступные темы и коды.")
        return paths

    def exam_variant(self, part: ExamPart, request_id: str) -> tuple[Card, ...]:
        paths = {path for _, path in self.topics()}
        rng = random.Random(request_id)
        selected: list[Card] = []
        ids: set[str] = set()
        statements: set[str] = set()
        missing: list[int] = []
        for number in exam_numbers(part):
            path = self.root / "output" / "fipi-physics" / f"task-{number:02}.tex"
            cards = list(self._read_cards([path])) if path in paths else []
            rng.shuffle(cards)
            for card in cards:
                statement = " ".join(card.statement.split())
                if card.id in ids or statement in statements:
                    continue
                selected.append(replace(card, exam_number=number))
                ids.add(card.id)
                statements.add(statement)
                break
            else:
                missing.append(number)
        if missing:
            numbers = ", ".join(map(str, missing))
            raise ValueError(f"В ручной базе нет доступных задач ЕГЭ для номеров {numbers}.")
        return tuple(selected)

    @staticmethod
    def _read_cards(paths: list[Path]) -> tuple[Card, ...]:
        cards: dict[str, Card] = {}
        hashes: set[str] = set()
        for path in dict.fromkeys(paths):
            text = path.read_text(encoding="utf-8").split(r"\begin{document}", 1)[-1]
            intro = re.split(r"(?m)^\s*\\BankTask\s*(?=\{)", text, maxsplit=1)[0]
            # A standalone BankTask call, never its macro definition or a comment.
            for match in re.finditer(r"(?m)^\s*\\BankTask\s*(?=\{)", text):
                identifier, end = group(text, match.end())
                statement, end = group(text, end)
                solution, _ = group(text, end)
                digest = hashlib.sha256(" ".join(statement.split()).encode()).hexdigest()
                if identifier not in cards and digest not in hashes:
                    cards[identifier] = Card(identifier, statement, solution, path.parent, intro)
                    hashes.add(digest)
        return tuple(cards.values())

    def lesson_candidates(self, topic: str, exam_part: int | None) -> tuple[Card, ...]:
        groups = [self._read_cards(paths) for paths in self._lesson_paths(topic, exam_part)]
        return _unique_cards(_interleave(groups))

    def _lesson_paths(
        self, topic: str, exam_part: int | None, *, include_chapter_exam: bool = False
    ) -> list[list[Path]]:
        queries = dict.fromkeys(value.strip() for value in topic.split(";") if value.strip())
        if not queries:
            raise ValueError("Укажите тему или часть ЕГЭ.")
        groups = []
        for query in queries:
            try:
                groups.append(
                    self._paths(query, exam_part, include_chapter_exam=include_chapter_exam)
                )
            except ValueError:
                raise ValueError(f"В выбранном разделе банка не найдена тема «{query}».") from None
        return groups

    def varied_lesson_candidates(
        self, topic: str, exam_part: int | None, request_id: str, prefer_harder: bool
    ) -> tuple[Card, ...]:
        paths = dict.fromkeys(
            chain.from_iterable(self._lesson_paths(topic, exam_part, include_chapter_exam=True))
        )
        regular: dict[str, list[Card]] = {}
        advanced: list[list[Card]] = []
        for path in paths:
            cards = list(self._read_cards([path]))
            if (number := _exam_bank_number(path)) is not None:
                cards = [replace(card, exam_number=number) for card in cards]
                if number >= 21:
                    advanced.append(cards)
                else:
                    regular[path.stem] = cards
            else:
                subtopic = ".".join(_task_code(path).split(".")[:2])
                regular.setdefault(subtopic, []).extend(cards)

        rng = random.Random(request_id)
        regular_groups = list(regular.values())
        for group in chain(regular_groups, advanced):
            rng.shuffle(group)
        rng.shuffle(regular_groups)
        rng.shuffle(advanced)
        # Round-robin within each pool. With a difficulty preference, alternate the pools too.
        if prefer_harder:
            return _unique_cards(_interleave((_interleave(advanced), _interleave(regular_groups))))
        return _unique_cards(_interleave(_interleave((advanced, regular_groups))))


def _interleave[T](groups: Iterable[Iterable[T]]) -> Iterable[T]:
    return (value for values in zip_longest(*groups) for value in values if value is not None)


def _unique_cards(cards: Iterable[Card]) -> tuple[Card, ...]:
    selected: list[Card] = []
    ids: set[str] = set()
    statements: set[str] = set()
    for card in cards:
        statement = " ".join(card.statement.split())
        if card.id not in ids and statement not in statements:
            selected.append(card)
            ids.add(card.id)
            statements.add(statement)
    return tuple(selected)


class Renderer(Protocol):
    async def render(
        self, request_id: str, topic: str, lesson: tuple[Card, ...], homework: tuple[Card, ...]
    ) -> tuple[StoredFile, ...]: ...


class BankDocuments(LatexDocuments):
    """Compile reviewed repository TeX only. User/model text is always escaped."""

    def __init__(self, root: Path, *, engine: str = "xelatex", output_dir: str = "output/pdf"):
        super().__init__(engine=engine, output_dir=output_dir)
        self.root = root.resolve()
        self.assets: dict[str, bytes] = {}

    def _write_source(self, source: str, preparation_id: str, version: int, name: str) -> Path:
        directory = super()._write_source(source, preparation_id, version, name)
        for filename, content in self.assets.items():
            (directory / filename).write_bytes(content)
        return directory

    def relocate(self, text: str, directory: Path) -> str:
        def replace(match: re.Match[str]) -> str:
            path = (directory / match[2]).resolve()
            if (
                not path.is_relative_to(self.root / "output")
                or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".pdf")
                or not path.is_file()
                or path.stat().st_size > 10_000_000
            ):
                raise ValueError("Недоступен рисунок локальной задачи")
            content = path.read_bytes()
            name = "asset-" + hashlib.sha256(content).hexdigest()[:20] + path.suffix.lower()
            self.assets[name] = content
            return match[1] + "{" + name + "}"

        return re.sub(r"(\\includegraphics(?:\[[^]]*\])?)\{([^}]+)\}", replace, text)

    async def render(
        self,
        request_id: str,
        topic: str,
        lesson: tuple[Card, ...],
        homework: tuple[Card, ...],
        *,
        assessment: bool = False,
    ) -> tuple[StoredFile, ...]:
        style = self.root / "knowledge/physics/tex"
        self.assets = {"physics-textbook.sty": (style / "physics-textbook.sty").read_bytes()}
        self.assets.update({p.name: p.read_bytes() for p in (style / "fonts").glob("*.otf")})
        preamble = (
            r"\documentclass[12pt,a4paper]{article}"
            "\n"
            r"\usepackage{physics-textbook,graphicx,needspace}"
            "\n"
            r"\usetikzlibrary{decorations.pathmorphing,arrows.meta,patterns,calc}"
            "\n"
            r"\begin{document}"
            "\n"
        )
        files = []
        title = "Проверочная" if assessment else "Занятие и ДЗ"
        parts = [
            ("student", title, lesson + homework, False),
            (
                "teacher",
                "Для преподавателя: проверочная"
                if assessment
                else "Для преподавателя: занятие и ДЗ",
                lesson + homework,
                True,
            ),
        ]
        for name, title, cards, answers in parts:
            if not cards:
                continue
            body = [r"\section*{" + escape_text(title + ": " + topic) + "}"]
            if answers:
                body.append(
                    escape_text("Решения из ручного банка требуют проверки преподавателем.")
                )
            if not assessment:
                body.append(r"\section*{Занятие}")
            introduced: set[str] = set()
            for number, card in enumerate(cards, 1):
                if card.intro not in introduced and card.intro.strip():
                    body.append(self.relocate(card.intro, card.directory))
                    introduced.add(card.intro)
                if number == len(lesson) + 1:
                    body.append(r"\section*{Домашнее задание}")
                displayed = number - len(lesson) if number > len(lesson) else number
                exam_label = f" (ЕГЭ №{card.exam_number})" if card.exam_number is not None else ""
                body.append(
                    r"\par\medskip\noindent\textbf{"
                    + str(displayed)
                    + ".}"
                    + exam_label
                    + " "
                    + self.relocate(card.statement, card.directory)
                )
                if answers:
                    body.append(self.relocate(card.solution, card.directory))
                else:
                    body.append(r"\par\vspace{15mm}")
            pdf = await self._compile(
                preamble + "\n".join(body) + r"\end{document}",
                request_id,
                1,
                name + "-assessment" if assessment else name,
            )
            files.append(
                StoredFile(
                    name=pdf.name,
                    content_base64=base64.b64encode(pdf.content).decode(),
                    audience="teacher" if answers else "student",
                    section="assessment" if assessment else "lesson",
                )
            )
        return tuple(files)


class LessonBuilder:
    def __init__(self, catalog: LocalCatalog, renderer: Renderer):
        self.catalog, self.renderer = catalog, renderer

    async def __call__(self, request: ToolRequest) -> ToolResult:
        if request.student_context:
            raise ValueError("Составление занятия не принимает контекст ученика")
        part = full_exam_part(request.topic)
        if part is not None:
            if request.exam_part not in (None, part):
                raise ValueError("Указаны разные части ЕГЭ.")
            lesson = await asyncio.to_thread(self.catalog.exam_variant, part, request.request_id)
            return await self._render(request, lesson, ())
        if request.varied or request.prefer_harder:
            candidates = await asyncio.to_thread(
                self.catalog.varied_lesson_candidates,
                request.topic,
                request.exam_part,
                request.request_id,
                request.prefer_harder,
            )
        else:
            candidates = await asyncio.to_thread(
                self.catalog.lesson_candidates, request.topic, request.exam_part
            )
        count = request.lesson_count + request.homework_count
        if len(candidates) < count:
            raise ValueError(
                f"В ручной базе {len(candidates)} уникальных задач; нужно {count}. "
                "Уменьшите количество или расширьте тему."
            )
        lesson = candidates[: request.lesson_count]
        homework = candidates[request.lesson_count : count]
        return await self._render(request, lesson, homework)

    async def _render(
        self, request: ToolRequest, lesson: tuple[Card, ...], homework: tuple[Card, ...]
    ) -> ToolResult:
        files = await self.renderer.render(
            request.request_id, request.topic_label or request.topic, lesson, homework
        )
        return ToolResult(
            text=f"Занятие: {len(lesson)} задач. ДЗ: {len(homework)} задач. "
            "Подбор из ручной базы без контекста ученика; решения — только преподавателю.",
            files=files,
            lesson_ids=tuple(c.id for c in lesson),
            homework_ids=tuple(c.id for c in homework),
            lesson_tasks=tuple(
                TaskCard(id=c.id, statement=c.intro + "\n" + c.statement, solution=c.solution)
                for c in lesson
            ),
            homework_tasks=tuple(
                TaskCard(id=c.id, statement=c.intro + "\n" + c.statement, solution=c.solution)
                for c in homework
            ),
        )
