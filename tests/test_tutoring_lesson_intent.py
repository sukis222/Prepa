"""Free-text lesson drafts share the confirmed queue used by the lesson menu."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_tutoring import MemoryRepository

from prepa.agents.orchestrator.router import AgentAction
from prepa.tutoring.catalog import LessonBuilder, LocalCatalog
from prepa.tutoring.orchestrator import Orchestrator
from prepa.tutoring.state import Pupil, Workspace
from prepa.tutoring.topics import TopicMenu


@pytest.fixture(scope="module")
def real_catalog():
    catalog = LocalCatalog(Path(__file__).resolve().parents[1])
    return catalog, TopicMenu.from_catalog(catalog)


def test_complete_natural_lesson_waits_for_confirmation():
    async def scenario():
        repo = MemoryRepository()
        pupil = Pupil(id="vasya", name="Вася Петров", username="vpetrov", compact="Личный профиль")
        repo.states[1] = Workspace(students={pupil.id: pupil}).model_dump(mode="json")
        llm = AsyncMock()
        llm.generate.return_value = {
            "action": "lesson",
            "pupil": "Вася",
            "topics": ["1.1", "Закон Паскаля"],
            "lesson_count": 5,
            "homework_count": 10,
        }
        bot = Orchestrator(repo, frozenset({1}), "test_bot", "topics", llm)
        await bot.handle(
            1,
            "Составь занятие для Васи по темам 1.1 и закон Паскаля, 5 на урок и 10 на дом",
            event_id="request",
        )
        state = repo.read()
        assert not state.jobs
        preview = list(state.outbox.values())[-1]
        assert "Вася Петров" in preview.text and "1.1; Закон Паскаля" in preview.text
        assert "@vpetrov" not in llm.generate.await_args.kwargs["user_prompt"]

        await bot.handle(1, "Да!", event_id="confirm")
        await bot.handle(1, "Да!", event_id="confirm")
        (job,) = repo.read().jobs.values()
        assert job.action == AgentAction.BUILD_LESSON
        assert job.student_id == pupil.id
        assert job.request.topic == "1.1; Закон Паскаля"
        assert (job.request.lesson_count, job.request.homework_count) == (5, 10)
        assert not job.request.student_context
        assert llm.generate.await_count == 1

    asyncio.run(scenario())


def test_natural_lesson_keeps_slots_and_asks_only_for_missing_data():
    async def scenario():
        repo = MemoryRepository()
        pupils = {
            "vasya_a": Pupil(id="vasya_a", name="Вася Иванов", username="vasya1"),
            "vasya_b": Pupil(id="vasya_b", name="Вася Петров", username="vasya2"),
        }
        repo.states[1] = Workspace(students=pupils).model_dump(mode="json")
        llm = AsyncMock()
        llm.generate.side_effect = [
            {"action": "lesson", "topics": ["Давление"]},
            {"action": "lesson", "pupil": "Вася", "lesson_count": 5},
            {"action": "lesson", "homework_count": 0},
        ]
        bot = Orchestrator(repo, frozenset({1}), "test_bot", "topics", llm)

        async def say(text):
            await bot.handle(1, text, event_id=text)
            return list(repo.read().outbox.values())[-1]

        message = await say("Давление")
        assert "Выберите ученика" in message.text
        assert "Вася Иванов" in dict(message.buttons) and "Вася Петров" in dict(message.buttons)
        assert "на занятие" in message.text and "на ДЗ" in message.text
        message = await say("Вася, 5 задач на занятие")
        assert "однозначно" in message.text and "Сколько задач нужно на ДЗ" in message.text
        assert "1–30" not in message.text
        message = await say(dict(message.buttons)["Вася Петров"])
        assert message.text == "Сколько задач нужно на ДЗ (0–20)?"
        message = await say("Без ДЗ")
        assert "Ученик: Вася Петров" in message.text and "Тема: Давление" in message.text
        assert not repo.read().jobs

        await say(dict(message.buttons)["Подтвердить"])
        (job,) = repo.read().jobs.values()
        assert job.student_id == "vasya_b"
        assert (job.request.lesson_count, job.request.homework_count) == (5, 0)
        assert not repo.read().sessions
        parsed = [json.loads(call.kwargs["user_prompt"]) for call in llm.generate.await_args_list]
        assert [p.get("pending_lesson_fields") for p in parsed] == [
            None,
            ["pupil", "lesson_count", "homework_count"],
            ["homework_count"],
        ]

    asyncio.run(scenario())


def test_natural_thermodynamics_reaches_the_real_exam_bank(real_catalog):
    async def scenario():
        catalog, topics = real_catalog
        repo = MemoryRepository()
        pupil = Pupil(id="vasya", name="Вася", username="vpetrov")
        repo.states[1] = Workspace(students={pupil.id: pupil}).model_dump(mode="json")
        llm = AsyncMock()
        llm.generate.return_value = {
            "action": "lesson",
            "pupil": "Вася",
            "topics": ["термодинамики"],
            "chapters": ["2"],
            "exam_part": 1,
            "lesson_count": 6,
            "homework_count": 7,
        }
        bot = Orchestrator(repo, frozenset({1}), "test_bot", topics, llm, catalog=catalog)
        await bot.handle(
            1,
            "Для Васи занятие по термодинамике, 6 на урок и 7 на ДЗ из первой части",
            event_id="thermodynamics",
        )
        state = repo.read()
        assert not state.jobs
        assert "Термодинамика" in list(state.outbox.values())[-1].text
        await bot.handle(1, "Да", event_id="confirm")
        (job,) = repo.read().jobs.values()
        assert (job.request.topic, job.request.exam_part) == ("ЕГЭ 8", 1)
        llm.generate.assert_awaited_once()
        payload = json.loads(llm.generate.await_args.kwargs["user_prompt"])
        assert payload["catalog_chapters"]["2"] == "Молекулярная физика и термодинамика"
        assert "catalog_topics" not in payload
        renderer = AsyncMock()
        renderer.render.return_value = ()
        result = await LessonBuilder(catalog, renderer)(job.request)

        assert len(result.lesson_ids) == 6 and len(result.homework_ids) == 7
        expected = catalog.candidates("ЕГЭ 8", exam_part=1)
        assert result.lesson_ids + result.homework_ids == tuple(card.id for card in expected[:13])

    asyncio.run(scenario())


@pytest.mark.parametrize("selection", ["2.11.4", "1.1", None])
def test_natural_topic_resolution_uses_chapter_candidates_and_checks_model_choice(
    real_catalog, selection
):
    async def scenario():
        catalog, topics = real_catalog
        repo = MemoryRepository()
        pupil = Pupil(id="vasya", name="Вася", username="vpetrov")
        repo.states[1] = Workspace(students={pupil.id: pupil}).model_dump(mode="json")
        llm = AsyncMock()
        llm.generate.side_effect = [
            {
                "action": "lesson",
                "pupil": "Вася",
                "topics": ["подвели тепло, изменили внутреннюю энергию и совершили работу"],
                "chapters": ["2"],
                "lesson_count": 1,
                "homework_count": 1,
            },
            {"code": selection},
            {"action": "lesson", "topics": ["2.6.4"]},
        ]
        bot = Orchestrator(repo, frozenset({1}), "test_bot", topics, llm, catalog=catalog)
        await bot.handle(
            1,
            "Для Васи подбери задачи, где подвели тепло и совершили работу, "
            "одну на урок и одну на ДЗ",
            event_id="request",
        )
        state = repo.read()
        assert not state.jobs
        assert llm.generate.await_count == 2
        second_prompt = json.loads(llm.generate.await_args.kwargs["user_prompt"])
        offered = second_prompt["catalog_topics"]
        assert offered["2.11.4"] == "Первый закон термодинамики"
        assert all(code in ("2", "2-thermal") or code.startswith("2.") for code in offered)

        message = list(state.outbox.values())[-1]
        if selection == "2.11.4":
            assert "Первый закон термодинамики" in message.text
        else:
            assert "/confirm" not in dict(message.buttons).values()
            await bot.handle(1, "2.6.4", event_id="clarify")
            message = list(repo.read().outbox.values())[-1]
            assert "Изобарный процесс" in message.text
            assert "Вася" in message.text
        assert "/confirm" in dict(message.buttons).values()
        await bot.handle(1, "Да", event_id="confirm")
        (job,) = repo.read().jobs.values()
        expected = "2.11.4" if selection == "2.11.4" else "2.6.4"
        assert (job.request.topic, job.student_id) == (expected, pupil.id)
        assert (job.request.lesson_count, job.request.homework_count) == (1, 1)

    asyncio.run(scenario())


def test_natural_broad_thermodynamics_keeps_variety_and_difficulty_preferences(real_catalog):
    async def scenario():
        catalog, topics = real_catalog
        repo = MemoryRepository()
        pupil = Pupil(id="vasya", name="Вася", username="vpetrov")
        repo.states[1] = Workspace(students={pupil.id: pupil}).model_dump(mode="json")
        llm = AsyncMock()
        llm.generate.return_value = {
            "action": "lesson",
            "pupil": "Вася",
            "topics": ["термодинамика"],
            "chapters": ["2"],
            "varied": True,
            "prefer_harder": True,
            "lesson_count": 6,
            "homework_count": 7,
        }
        bot = Orchestrator(repo, frozenset({1}), "test_bot", topics, llm, catalog=catalog)
        await bot.handle(
            1,
            "Васе разные задачи по термодинамике, в том числе из второй части, 6 на урок и 7 на ДЗ",
            event_id="request",
        )
        assert not repo.read().jobs
        await bot.handle(1, "Да", event_id="confirm")
        (job,) = repo.read().jobs.values()
        assert job.request.topic == "2-thermal"
        assert job.request.exam_part is None
        assert job.request.varied and job.request.prefer_harder
        llm.generate.assert_awaited_once()

        renderer = AsyncMock()
        renderer.render.return_value = ()
        result = await LessonBuilder(catalog, renderer)(job.request)
        ids = result.lesson_ids + result.homework_ids
        part_two = {card.id for card in catalog.candidates(job.request.topic, exam_part=2)}
        assert len(result.lesson_ids) == 6 and len(result.homework_ids) == 7
        assert len(set(ids)) == 13
        assert 0 < len(set(ids) & part_two) < len(ids)

    asyncio.run(scenario())
