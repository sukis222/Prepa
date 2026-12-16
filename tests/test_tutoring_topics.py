from pathlib import Path

import pytest

from prepa.tutoring.catalog import LocalCatalog
from prepa.tutoring.topics import TopicMenu


def test_real_catalog_has_section_and_ege_navigation():
    root = Path(__file__).resolve().parents[1]
    menu = TopicMenu.from_catalog(LocalCatalog(root))
    text, sections = menu.view()
    assert text == "Разделы каталога\nВыберите раздел."
    assert ("Механика", "/topics 1 0") in sections
    assert ("Электродинамика", "/topics 3 0") in sections
    assert ("Задания ЕГЭ", "/topics ege 0") in sections
    assert len(sections) == 11
    assert sections[-2:] == (
        ("Первая часть ЕГЭ", "/topic_select ege-full-1"),
        ("Вторая часть ЕГЭ", "/topic_select ege-full-2"),
    )
    assert menu.selection("ege-full-1") == "Первая часть ЕГЭ"
    assert menu.selection("ege-full-2") == "Вторая часть ЕГЭ"

    text, subtopics = menu.view("3.9")
    assert "Электродинамика → Закон Ома" in text
    assert ("Закон Ома для участка цепи", "/topics 3.9.1 0") in subtopics
    assert ("Выбрать эту тему", "/topic_select 3.9") in subtopics
    assert ("Назад", "/topics 3 1") in subtopics
    assert menu.selection("3.9") == "3.9"
    assert menu.selection("3.9.1") == "3.9.1"

    assert ("Вторая часть", "/topics ege-second 0") in menu.view("ege")[1]
    assert ("Выбрать эту тему", "/topic_select ege-24") in menu.view("ege-24")[1]
    assert menu.selection("ege-24") == "ЕГЭ 24"


def test_topic_navigation_paginates_and_marks_missing_or_unlinked_tasks(tmp_path):
    catalog = LocalCatalog(tmp_path)
    catalog.index.parent.mkdir()
    directory = tmp_path / "output" / "topics"
    directory.mkdir(parents=True)
    (directory / "task-1-2-1.tex").write_bytes(b"\xff")
    (directory / "task-1-3.tex").touch()  # No catalog link for this file.
    lines = ["<summary>1. Механика</summary>"]
    lines.extend(f"- 1.{number}. Тема {number}" for number in range(1, 13))
    lines.extend(
        (
            "  - 1.2.1. Подтема, [Задачи](../output/topics/task-1-2-1.tex)",
            "  - 1.2.2. Несуществующий файл, [Задачи](../output/topics/task-1-2-2.tex)",
        )
    )
    catalog.index.write_text("\n".join(lines), encoding="utf-8")
    menu = TopicMenu.from_catalog(catalog)

    first = menu.view("1")[1]
    second = menu.view("1", 1)[1]
    assert len([item for item in first if item[0].startswith("Тема ")]) == 8
    assert len([item for item in second if item[0].startswith("Тема ")]) == 4
    assert ("Следующая страница", "/topics 1 1") in first
    assert ("Предыдущая страница", "/topics 1 0") in second
    assert ("Назад", "/topics 1 1") in menu.view("1.12")[1]
    assert menu.selection("1.2") == "1.2"
    assert menu.title("1.2.1") == "Подтема"
    assert "пока нет задач" in menu.view("1.2.2")[0]
    with pytest.raises(ValueError):
        menu.selection("1.3")
    with pytest.raises(ValueError):
        menu.view("1", 2)
    with pytest.raises(KeyError):
        menu.view("unknown")


def test_incomplete_exam_part_keeps_individual_number_available(tmp_path):
    catalog = LocalCatalog(tmp_path)
    catalog.index.parent.mkdir()
    directory = catalog.root / "output" / "fipi-physics"
    directory.mkdir(parents=True)
    (directory / "task-21.tex").touch()
    catalog.index.write_text(
        "| 21 | [Качественные задачи](../output/fipi-physics/task-21.tex) |\n", encoding="utf-8"
    )
    menu = TopicMenu.from_catalog(catalog)

    assert menu.view()[1] == (("Задания ЕГЭ", "/topics ege 0"),)
    assert menu.selection("ege-21") == "ЕГЭ 21"
