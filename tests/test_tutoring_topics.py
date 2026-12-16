from pathlib import Path

import pytest

from prepa.tutoring.catalog import (
    THERMODYNAMIC_SUBTOPICS,
    THERMODYNAMICS,
    LocalCatalog,
    exam_topic_numbers,
)
from prepa.tutoring.topics import TopicMenu, match_lesson_options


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
    assert not menu.has_full_exam(2)


def test_lesson_resolution_uses_available_chapters_and_inflected_names():
    catalog = LocalCatalog(Path(__file__).resolve().parents[1])
    menu = TopicMenu.from_catalog(catalog)
    assert menu.has_full_exam(1) and menu.has_full_exam(2)
    assert menu.lesson_chapters()["2"] == "Молекулярная физика и термодинамика"
    thermal = menu.lesson_options(("2",), None)
    assert "3.9" not in thermal and "2.13" not in thermal
    assert thermal["2"] == "Молекулярная физика и термодинамика"
    assert match_lesson_options("по термодинамике", thermal) == (THERMODYNAMICS,)
    assert match_lesson_options("по первому закону термодинамики", thermal) == ("2.11.4",)
    assert match_lesson_options("по квантовой термодинамике", thermal) == ()
    first = menu.lesson_options(("2",), 1)
    assert set(first) == {"ЕГЭ 7", "ЕГЭ 8", "ЕГЭ 9", "ЕГЭ 10"}
    assert match_lesson_options("термодинамики", first) == ("ЕГЭ 8",)
    assert match_lesson_options("первый закон термодинамики", first) == ()
    assert match_lesson_options("задание 23", first) == ()
    assert match_lesson_options("задание 23", menu.lesson_exam_options(None)) == ("ЕГЭ 23",)
    second = menu.lesson_options(("2",), 2)
    assert set(second) == {"ЕГЭ 23", "ЕГЭ 24", THERMODYNAMICS}
    assert match_lesson_options("по термодинамике", second) == (THERMODYNAMICS,)
    assert not menu.lesson_options(("4",), 2)
    assert catalog.candidates("термодинамики", 1) == catalog.candidates("ЕГЭ 8", 1)
    assert catalog.candidates("по термодинамике", 1) == catalog.candidates("ЕГЭ 8", 1)
    assert {" ".join(card.statement.split()) for card in catalog.candidates("2.11")} < {
        " ".join(card.statement.split()) for card in catalog.candidates("2")
    }


def test_numbered_exam_request_goes_to_numbered_bank():
    catalog = LocalCatalog(Path(__file__).resolve().parents[1])
    prompt = "Дай 6 задач из 12-го задания ЕГЭ по магнетизму и 7 на ДЗ"
    assert exam_topic_numbers(prompt) == (12,)
    assert exam_topic_numbers("Задание ЕГЭ №12 и ЕГЭ 25") == (12, 25)
    assert exam_topic_numbers("Тема 3.9.1, 6 задач к ЕГЭ и 7 на ДЗ") == ()
    selected = catalog.candidates(prompt)
    assert selected == catalog.candidates("ЕГЭ 12")
    assert all(card.directory.name == "fipi-physics" for card in selected)
    with pytest.raises(ValueError, match="Тема не найдена"):
        catalog.candidates(prompt, 2)


def test_electrodynamics_overviews_keep_their_own_subtopics():
    catalog = LocalCatalog(Path(__file__).resolve().parents[1])
    topics = TopicMenu.from_catalog(catalog)
    options = topics.lesson_options(("3",), None)

    for query, code, prefixes in (
        ("по электростатике", "3-electrostatics", ("3.2", "3.7")),
        ("по магнетизму", "3-magnetism", ("3.17", "3.19")),
    ):
        assert match_lesson_options(query, options) == (code,)
        assert topics.selection(code) == code
        cards = catalog.varied_lesson_candidates(code, None, "chapter", False)
        assert all(card.exam_number is None for card in cards)
        card_ids = {card.id for card in cards}
        assert all(
            card_ids.intersection(card.id for card in catalog.candidates(p)) for p in prefixes
        )


def test_varied_thermodynamics_interleaves_subtopics_and_part_two():
    catalog = LocalCatalog(Path(__file__).resolve().parents[1])
    standard = catalog.varied_lesson_candidates(THERMODYNAMICS, None, "draft-a", False)[:13]
    harder = catalog.varied_lesson_candidates(THERMODYNAMICS, None, "draft-a", True)[:13]
    assert harder == catalog.varied_lesson_candidates(THERMODYNAMICS, None, "draft-a", True)[:13]
    assert harder != catalog.varied_lesson_candidates(THERMODYNAMICS, None, "draft-b", True)[:13]
    assert len({card.id for card in harder}) == 13
    assert len({" ".join(card.statement.split()) for card in harder}) == 13
    assert {card.exam_number for card in standard} == {None, 8, 23, 24}
    covered = []
    selected_ids = {card.id for card in standard}
    for subtopic in THERMODYNAMIC_SUBTOPICS[:-1]:
        covered.append(selected_ids.intersection(card.id for card in catalog.candidates(subtopic)))
    assert sum(map(bool, covered)) >= 3
    assert sum(card.exam_number in (23, 24) for card in harder) > sum(
        card.exam_number in (23, 24) for card in standard
    )
    assert {
        card.exam_number
        for card in catalog.varied_lesson_candidates(THERMODYNAMICS, 1, "draft-a", True)
    } == {8}
    assert {
        card.exam_number
        for card in catalog.varied_lesson_candidates(THERMODYNAMICS, 2, "draft-a", True)
    } == {23, 24}
    all_molecular_physics = catalog.varied_lesson_candidates("2", None, "draft-a", True)
    assert {card.exam_number for card in all_molecular_physics} == {
        None,
        7,
        8,
        9,
        10,
        23,
        24,
    }
