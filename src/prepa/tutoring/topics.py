"""Telegram navigation over topic codes and task links in the local catalog."""

import re
from dataclasses import dataclass

from prepa.tutoring.catalog import (
    CHAPTER_EXAM_NUMBERS,
    EXAM_PART_TITLES,
    THERMODYNAMIC_NUMBERS,
    THERMODYNAMICS,
    THERMODYNAMICS_TITLE,
    TOPIC_OVERVIEWS,
    LocalCatalog,
    exam_numbers,
    exam_topic_number,
    topic_terms,
)

ROOT = "root"
PAGE_SIZE = 8
ROOT_PAGE_SIZE = 11
SECTION = re.compile(r"<summary>(\d+)\.\s+(.+?)</summary>")
TOPIC = re.compile(r"\s*-\s+(\d+(?:\.\d+)+)\.\s+(.+)")
TOPIC_CODE = re.compile(r"\d+(?:\.\d+)+")
TASK_LINK = re.compile(r"\]\(([^)]+/task-[^)]+\.tex)\)")
TOPIC_TASK = re.compile(r"task-(\d+(?:-\d+)+)")
EXAM_ROW = re.compile(r"\|\s*(\d{1,2})\s*\|\s*\[([^\]]+)\]\(([^)]+)\)")


def match_lesson_options(query: str, options: dict[str, str]) -> tuple[str, ...]:
    """Return exact codes or the strongest phrase matches in the supplied scope."""
    identifier = query.strip().casefold()
    if number := exam_topic_number(query):
        identifier = f"егэ {number}"
    for code in options:
        if code.casefold() == identifier:
            return (code,)
    terms = topic_terms(query)
    if not terms:
        return ()
    exact = tuple(code for code, label in options.items() if topic_terms(label) == terms)
    if exact:
        # A parent and a bank linked directly to its identically named leaf are distinct.
        return tuple(
            code for code in exact if not any(other.startswith(code + ".") for other in exact)
        )
    components = tuple(
        code
        for code, label in options.items()
        if terms in (topic_terms(component) for component in re.split(r"\s+и\s+|:", label))
    )
    if components:
        return components
    return tuple(code for code, label in options.items() if set(terms) <= set(topic_terms(label)))


@dataclass(frozen=True)
class _Topic:
    title: str
    parent: str
    query: str = ""


class TopicMenu:
    def __init__(self, topics: dict[str, _Topic]) -> None:
        self._topics = topics
        self._children: dict[str, list[str]] = {}
        for code, topic in topics.items():
            if code != ROOT:
                self._children.setdefault(topic.parent, []).append(code)

    @classmethod
    def from_catalog(cls, catalog: LocalCatalog) -> "TopicMenu":
        topics = {ROOT: _Topic("Разделы каталога", "")}
        exam: dict[str, _Topic] = {}
        available: set[str] = set()
        topic_directory = catalog.root / "output" / "topics"
        exam_directory = catalog.root / "output" / "fipi-physics"
        for line in catalog.index.read_text(encoding="utf-8").splitlines():
            if section := SECTION.fullmatch(line.strip()):
                code, title = section.groups()
                topics[code] = _Topic(title, ROOT)
            elif topic_match := TOPIC.fullmatch(line):
                code, title = topic_match.groups()
                parts = code.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    parent = ".".join(parts[: depth - 1]) or ROOT
                    topics.setdefault(ancestor, _Topic(f"Раздел {ancestor}", parent))
                title = re.split(r"\s+—\s+|,\s*\[", title, maxsplit=1)[0].strip()
                topics[code] = _Topic(title, code.rpartition(".")[0])
            elif row := EXAM_ROW.match(line):
                number, title, source = row.groups()
                path = (catalog.index.parent / source).resolve()
                if path == exam_directory / f"task-{int(number):02}.tex" and path.is_file():
                    part = "ege-first" if int(number) <= 20 else "ege-second"
                    exam[f"ege-{number}"] = _Topic(f"№{number}. {title}", part, f"ЕГЭ {number}")

            for source in TASK_LINK.findall(line):
                linked = (catalog.index.parent / source).resolve()
                if linked.parent != topic_directory or not linked.is_file():
                    continue
                if path_code := TOPIC_TASK.fullmatch(linked.stem):
                    path_parts = path_code[1].split("-")
                    available.update(
                        ".".join(path_parts[:depth]) for depth in range(1, len(path_parts) + 1)
                    )

        for code in available & topics.keys():
            topic = topics[code]
            topics[code] = _Topic(topic.title, topic.parent, code)
        for code, (title, prefixes) in TOPIC_OVERVIEWS.items():
            chapter = code.partition("-")[0]
            if chapter in topics and any(prefix in available for prefix in prefixes):
                topics[code] = _Topic(title, chapter, code)
        if exam:
            topics["ege"] = _Topic("Задания ЕГЭ", ROOT)
            exam_parts = {topic.parent for topic in exam.values()}
            for code, title in (("ege-first", "Первая часть"), ("ege-second", "Вторая часть")):
                if code in exam_parts:
                    topics[code] = _Topic(title, "ege")
            topics.update(exam)
            for exam_part, title in EXAM_PART_TITLES.items():
                if all(f"ege-{number}" in exam for number in exam_numbers(exam_part)):
                    topics[f"ege-full-{exam_part}"] = _Topic(title, ROOT, title)
        return cls(topics)

    def title(self, code: str) -> str:
        return self._topics[code].title

    def selection(self, code: str) -> str:
        query = self._topics[code].query
        if not query:
            raise ValueError("Для этой темы нет доступного набора задач.")
        return query

    def lesson_chapters(self) -> dict[str, str]:
        return {
            code: self.title(code)
            for code in self._children.get(ROOT, ())
            if code.isascii() and code.isdecimal() and self._topics[code].query
        }

    def syllabus(self) -> dict[str, str]:
        """Return the numbered topics, including those without linked tasks."""
        return {
            code: topic.title for code, topic in self._topics.items() if TOPIC_CODE.fullmatch(code)
        }

    def has_full_exam(self, part: int) -> bool:
        return f"ege-full-{part}" in self._topics

    def lesson_options(self, chapters: tuple[str, ...], exam_part: int | None) -> dict[str, str]:
        if exam_part is not None:
            exam_options = self.lesson_exam_options(exam_part)
            if chapters:
                allowed_codes = {
                    f"ЕГЭ {number}"
                    for chapter in chapters
                    for number in CHAPTER_EXAM_NUMBERS.get(chapter, ())
                }
                exam_options = {
                    code: title for code, title in exam_options.items() if code in allowed_codes
                }
            if exam_part == 2 and any(
                f"ЕГЭ {number}" in exam_options for number in THERMODYNAMIC_NUMBERS
            ):
                exam_options[THERMODYNAMICS] = THERMODYNAMICS_TITLE
            return exam_options
        return {
            topic.query: topic.title
            for code, topic in self._topics.items()
            if topic.query
            and code[0].isascii()
            and code[0].isdecimal()
            and (not chapters or re.split(r"[.-]", code, maxsplit=1)[0] in chapters)
        }

    def lesson_exam_options(self, exam_part: int | None) -> dict[str, str]:
        parents = {None: {"ege-first", "ege-second"}, 1: {"ege-first"}, 2: {"ege-second"}}
        return {
            topic.query: topic.title.partition(". ")[2]
            for topic in self._topics.values()
            if topic.parent in parents.get(exam_part, set())
        }

    def view(self, code: str = ROOT, page: int = 0) -> tuple[str, tuple[tuple[str, str], ...]]:
        code = code or ROOT
        topic = self._topics[code]
        children = self._children.get(code, [])
        size = ROOT_PAGE_SIZE if code == ROOT else PAGE_SIZE
        if not 0 <= page <= max(0, (len(children) - 1) // size):
            raise ValueError("Такой страницы каталога нет.")

        start = page * size
        buttons = [
            (
                self._topics[child].title,
                f"/topic_select {child}" if child.startswith("ege-full-") else f"/topics {child} 0",
            )
            for child in children[start : start + size]
        ]
        if topic.query:
            buttons.append(("Выбрать эту тему", f"/topic_select {code}"))
        if page:
            buttons.append(("Предыдущая страница", f"/topics {code} {page - 1}"))
        if start + size < len(children):
            buttons.append(("Следующая страница", f"/topics {code} {page + 1}"))
        if topic.parent:
            siblings = self._children[topic.parent]
            parent_size = ROOT_PAGE_SIZE if topic.parent == ROOT else PAGE_SIZE
            parent_page = siblings.index(code) // parent_size
            buttons.append(("Назад", f"/topics {topic.parent} {parent_page}"))

        text = self._breadcrumb(code)
        if children:
            text += "\nВыберите раздел." if code == ROOT else "\nВыберите подтему."
        elif not topic.query:
            text += "\nВ этом разделе пока нет задач."
        return text, tuple(buttons)

    def _breadcrumb(self, code: str) -> str:
        titles: list[str] = []
        while code and code != ROOT:
            topic = self._topics[code]
            titles.append(topic.title)
            code = topic.parent
        return " → ".join(reversed(titles)) or self.title(ROOT)
