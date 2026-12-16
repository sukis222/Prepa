"""The tutoring assessment consumes confirmed topic labels and previously issued cards."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from prepa.documents.delivery import Attachment
from prepa.schemas.tutoring import TaskCard, ToolRequest
from prepa.tutoring.assessment import AssessmentBuilder, last_lesson_topics
from prepa.tutoring.catalog import BankDocuments, LocalCatalog
from prepa.tutoring.homework import homework_topics
from prepa.tutoring.state import Workspace


@pytest.fixture
def assessment(tmp_path, monkeypatch):
    style = tmp_path / "knowledge/physics/tex"
    style.mkdir(parents=True)
    (style / "physics-textbook.sty").touch()
    topics = tmp_path / "output/topics"
    topics.mkdir(parents=True)
    index = []
    banks = {
        "1.1": ("Закон Ома", [("a", "Первый"), ("b", "Второй"), ("c", "Третий")]),
        "1.2": ("Закон Архимеда", [("duplicate", "Второй"), ("e", "Другой")]),
        "1.3": ("Ошибка, погрешность", [("f", "Оцените ошибку")]),
        "1.4": ("Оценка", [("g", "Оценка один")]),
        "1.5": ("Оценка", [("h", "Оценка два")]),
    }
    for code, (name, cards) in banks.items():
        filename = "task-" + code.replace(".", "-") + ".tex"
        index.append(f"- {code}. {name} — [Задачи](../output/topics/{filename})")
        (topics / filename).write_text(
            "\\begin{document}\n"
            + "\n".join(
                f"\\BankTask{{{key}}}{{{problem}}}{{SECRET-{key}}}" for key, problem in cards
            ),
            encoding="utf-8",
        )
    (tmp_path / "knowledge/README.md").write_text("\n".join(index), encoding="utf-8")
    documents = BankDocuments(tmp_path)
    compile_pdf = AsyncMock(
        side_effect=lambda source, job, version, name: Attachment(f"{name}-v1.pdf", b"%PDF-fake")
    )
    monkeypatch.setattr(documents, "_compile", compile_pdf)
    return AssessmentBuilder(LocalCatalog(tmp_path), documents), compile_pdf


def run(builder, context, count=2, **history):
    return asyncio.run(
        builder(
            ToolRequest(
                request_id="assessment", student_context=context, lesson_count=count, **history
            )
        )
    )


def test_published_history_blocks_same_id_and_same_body(assessment):
    builder, compile_pdf = assessment
    history = TaskCard(id="old-id", statement="Другая подборка\nВторой")
    result = run(builder, "Разобрали: 1.1, Закон Архимеда", task_ids=("a",), tasks=(history,))
    assert result.lesson_ids == ("e", "c")
    assert [task.solution for task in result.lesson_tasks] == ["SECRET-e", "SECRET-c"]
    assert [(f.audience, f.section) for f in result.files] == [
        ("student", "assessment"),
        ("teacher", "assessment"),
    ]
    assert [f.name for f in result.files] == [
        "student-assessment-v1.pdf",
        "teacher-assessment-v1.pdf",
    ]
    student, teacher = [call.args[0] for call in compile_pdf.call_args_list]
    assert "Проверочная" in student and "Домашнее задание" not in student
    assert "Другой" in student and "Третий" in student and "SECRET" not in student
    assert "SECRET-e" in teacher and "SECRET-c" in teacher


def test_overlapping_topics_do_not_duplicate_a_card(assessment):
    builder, _ = assessment
    result = run(builder, "Разобрали: 1.1; 1.2; 1.1", count=4)
    assert result.lesson_ids == ("a", "duplicate", "e", "c")
    shortage = run(builder, "Пройдено: Закон Ома\nРазобрали: Закон Архимеда", count=5)
    assert not shortage.files and "доступно 4" in shortage.text


def test_practiced_homework_topics_respect_explicit_profile_status(assessment):
    builder, _ = assessment
    result = run(builder, "Отработано в ДЗ: 1.2\nНе пройдено: 1.2\nОтработано в ДЗ: 1.1")
    assert result.lesson_ids == ("a", "b")
    assert homework_topics(builder.catalog)["e"] == ("1.2",)


def test_demo_tutoring_profiles_can_build_assessments():
    root = Path(__file__).resolve().parents[1]
    workspace = Workspace.model_validate_json(
        (root / "data/demo/tutoring-students.json").read_text(encoding="utf-8")
    )
    builder = AssessmentBuilder(LocalCatalog(root), AsyncMock())
    assert len(workspace.students) == 3
    for pupil in workspace.students.values():
        assert pupil.user_id is None
        _, cards = builder._select(
            ToolRequest(
                request_id=pupil.id,
                lesson_count=3,
                student_context=pupil.compact,
                recent_topics=last_lesson_topics(pupil.journal),
            )
        )
        assert len(cards) == 3


@pytest.mark.parametrize(
    "context",
    [
        "",
        "В следующий раз разберём Закон Ома",
        "Не пройдено: Закон Ома",
        "Пройдено: на следующем уроке разберём Закон Ома",
        "- 1.1. Закон Ома — **Не пройдено**",
        "Разобрали: Оценка",
        "План: Разобрали: Закон Ома",
        "Пройдено: 1.234",
    ],
)
def test_unconfirmed_unknown_or_ambiguous_never_generates(assessment, context):
    builder, compile_pdf = assessment
    result = run(builder, context)
    assert "Уточните" in result.text and not result.files
    compile_pdf.assert_not_awaited()


def test_template_status_and_mixed_context(assessment):
    builder, _ = assessment
    result = run(builder, "- 1.1. Закон Ома — **Пройдено**\nПлан: Закон Архимеда")
    assert result.lesson_ids == ("a", "b")
    assert "Архимеда" not in result.text
    result = run(builder, "Пройдено: Ошибка, погрешность", count=1)
    assert result.lesson_ids == ("f",)


def test_repository_bank_selects_ohms_law_only(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    docs = BankDocuments(root, output_dir=str(tmp_path))
    compile_pdf = AsyncMock(return_value=Attachment("test.pdf", b"%PDF-fake"))
    monkeypatch.setattr(docs, "_compile", compile_pdf)
    result = run(
        AssessmentBuilder(LocalCatalog(root), docs),
        "Пройдено: Закон Ома\nВ следующий раз: Закон Архимеда",
        count=3,
    )
    assert len(set(result.lesson_ids)) == len(result.lesson_tasks) == 3
    assert {t.id for t in result.lesson_tasks} <= {
        card.id for card in LocalCatalog(root).candidates("3.9")
    }
    assert all(t.solution.strip() for t in result.lesson_tasks)
    student, teacher = [call.args[0] for call in compile_pdf.call_args_list]
    assert r"\textbf{Решение}" not in student and r"\textbf{Решение}" in teacher


def test_recheck_prepared_assessment_compares_the_old_and_new_card_formats(assessment):
    from prepa.tutoring.assessment import overlaps_issued

    builder, _ = assessment
    result = run(builder, "Пройдено: Закон Ома", count=1)
    assert overlaps_issued(result, {"a"}, ())
    for old in (
        "Первый",
        "Другое название\nПервый",
        "\\BookSubsection{z}{другая}\n% Source y: URL\n  Первый   ",
    ):
        assert overlaps_issued(result, set(), (TaskCard(id="another", statement=old),))
    for other in ("Раздел: Первый", "Первый и второй", "Другой"):
        assert not overlaps_issued(result, set(), (TaskCard(id="another", statement=other),))


def test_teacher_can_revise_a_topic_status(assessment):
    builder, compile_pdf = assessment
    withdrawn = run(builder, "Разобрали: Закон Ома\nНе пройдено: 1.1")
    assert not withdrawn.files
    compile_pdf.assert_not_awaited()
    confirmed = run(builder, "- 1.1. Закон Ома — **В процессе**\nПройдено: 1.1")
    assert confirmed.lesson_ids == ("a", "b")


def test_parent_does_not_expand_into_explicitly_uncovered_child(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    docs = BankDocuments(root, output_dir=str(tmp_path))
    compile_pdf = AsyncMock()
    monkeypatch.setattr(docs, "_compile", compile_pdf)
    result = run(
        AssessmentBuilder(LocalCatalog(root), docs),
        "Пройдено: Закон Ома\nВ процессе: 3.9.1",
        count=1,
    )
    assert not result.files
    compile_pdf.assert_not_awaited()


def test_recent_hint_cannot_introduce_an_unconfirmed_or_withdrawn_topic(assessment):
    builder, _ = assessment
    context = "Пройдено: 1.1\nНе пройдено: 1.2\nТрудности: 1.3"
    assert run(builder, context, count=3, recent_topics="1.2; 1.3").lesson_ids == ("a", "b", "c")


def test_short_recent_pool_backfills_from_allowed_review_and_preserves_history(assessment):
    builder, _ = assessment
    result = run(builder, "Пройдено: 1.1\nПройдено: 1.3", count=3, task_ids=("a",))
    assert result.lesson_ids == ("f", "b", "c")
    exhausted = run(builder, "Пройдено: 1.1\nПройдено: 1.3", count=5)
    assert not exhausted.files and "доступно 4" in exhausted.text


def test_review_slot_uses_a_distinct_question_even_when_recent_topic_has_an_alias(assessment):
    builder, _ = assessment
    result = run(builder, "Пройдено: 1.1; 1.2", count=3, recent_topics="1.1")
    # Old topic's first question aliases the second recent question. Reserve it
    # for the recent slot and use the next distinct older question for review.
    assert result.lesson_ids == ("a", "e", "b")
