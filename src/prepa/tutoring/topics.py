"""Telegram navigation over topic codes and task links in the local catalog."""

import re
from dataclasses import dataclass

from prepa.tutoring.catalog import EXAM_PART_TITLES, LocalCatalog, exam_numbers

ROOT = "root"
PAGE_SIZE = 8
ROOT_PAGE_SIZE = 11
SECTION = re.compile(r"<summary>(\d+)\.\s+(.+?)</summary>")
TOPIC = re.compile(r"\s*-\s+(\d+(?:\.\d+)+)\.\s+(.+)")
TASK_LINK = re.compile(r"\]\(([^)]+/task-[^)]+\.tex)\)")
TOPIC_TASK = re.compile(r"task-(\d+(?:-\d+)+)")
EXAM_ROW = re.compile(r"\|\s*(\d{1,2})\s*\|\s*\[([^\]]+)\]\(([^)]+)\)")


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
                        ".".join(path_parts[:depth]) for depth in range(2, len(path_parts) + 1)
                    )

        for code in available & topics.keys():
            topic = topics[code]
            topics[code] = _Topic(topic.title, topic.parent, code)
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
