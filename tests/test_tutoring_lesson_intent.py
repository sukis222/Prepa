"""Free-text lesson drafts share the confirmed queue used by the lesson menu."""

import asyncio
import json
from unittest.mock import AsyncMock

from test_tutoring import MemoryRepository

from prepa.agents.orchestrator.router import AgentAction
from prepa.tutoring.orchestrator import Orchestrator
from prepa.tutoring.state import Pupil, Workspace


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
            {"action": "lesson", "pupil": "@vasya2"},
            {"action": "lesson", "homework_count": 0},
        ]
        bot = Orchestrator(repo, frozenset({1}), "test_bot", "topics", llm)

        async def say(text):
            await bot.handle(1, text, event_id=text)
            return list(repo.read().outbox.values())[-1]

        message = await say("Давление")
        assert "имя" in message.text and "на занятие" in message.text and "на ДЗ" in message.text
        message = await say("Вася, 5 задач на занятие")
        assert "однозначно" in message.text and "Сколько задач нужно на ДЗ" in message.text
        assert "1–30" not in message.text
        message = await say("@vasya2")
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
            ["pupil", "homework_count"],
            ["homework_count"],
        ]

    asyncio.run(scenario())
