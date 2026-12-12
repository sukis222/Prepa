"""Hint coach, its leak guard, per-task and daily limits; scripted model, no network."""

import asyncio
import json
import re
from unittest.mock import AsyncMock

import pytest
from test_tutoring import FakeDocuments, MemoryRepository, local_bank

from prepa.agents.hint_coach import SAFE_HINT, HintCoach, leaks
from prepa.agents.hint_coach.agent import answer_numbers, numbers
from prepa.agents.orchestrator.router import AgentAction
from prepa.agents.runtime import AgentResponseError
from prepa.llm import LLMError
from prepa.schemas.tutoring import PastHint, TaskCard, ToolRequest, ToolResult
from prepa.tutoring import telegram
from prepa.tutoring.catalog import LessonBuilder
from prepa.tutoring.hints import HintTool, named_task
from prepa.tutoring.orchestrator import Orchestrator, hints_today, past_hints
from prepa.tutoring.state import Job, Workspace
from prepa.tutoring.tools import build_router
from prepa.tutoring.worker import Worker

TASKS = (
    TaskCard(
        id="shells",
        statement=r"Осколки летят со скоростями $40$ и $20\,\text{м/с}$ под углом $30^\circ$.",
        solution=r"$m_1v_1=m_2v_2\sin30^\circ$. Ответ: $4$.",
    ),
    TaskCard(
        id="balls",
        statement=r"Скорости шариков $1\,\text{м/с}$, после удара $0{,}5\,\text{м/с}$.",
        solution=r"$\frac{M}{m}=\frac{u+v}{v-u}=3$. Ответ: в $3$ раза.",
    ),
)


def reply(task_id="shells", text="Какие силы действуют на систему во время взрыва?", **extra):
    return {"action": "hint", "task_id": task_id, "level": 1, "text": text, **extra}


class Model:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def run(coroutine):
    return asyncio.run(coroutine)


# Leak guard ---------------------------------------------------------------------------


def test_numbers_read_latex_decimal_commas():
    assert numbers(r"$0{,}5\,\text{м/с}$ и 2.5, 40") == {0.5, 2.5, 40.0}
    assert answer_numbers(TASKS[0]) == {4.0}
    assert answer_numbers(TASKS[1]) == {3.0}
    assert answer_numbers(TaskCard(id="x", statement="", solution="Без итога")) == set()
    # A number of the answer that is already in the statement is not a secret.
    same = TaskCard(id="y", statement="Масса 2 кг", solution="Ответ: 2 кг")
    assert answer_numbers(same) == set()


@pytest.mark.parametrize(
    ("text", "task", "expected"),
    [
        ("Подумай, что сохраняется при взрыве.", TASKS[0], False),
        ("Отношение масс равно 4.", TASKS[0], True),
        ("Получится 3, проверь.", TASKS[0], False),  # 3 is the other task's answer
        ("Получится 3, проверь.", None, True),  # unknown task: guard every answer
        ("Ответ: сама сообрази", TASKS[0], True),
        ("Скорость 40 м/с из условия, а угол 30°.", TASKS[0], False),
        ("Сравни с задачей 4 и №4: там тот же приём.", TASKS[0], False),
        ("Посмотри на задание 3.", None, False),
    ],
)
def test_leaks(text, task, expected):
    assert leaks(text, task, TASKS) is expected


# Agent --------------------------------------------------------------------------------


def test_coach_sends_references_and_task_history():
    model = Model(json.dumps(reply()))
    previous = (PastHint(task_id="shells", text="Что сохраняется?"),)
    result = run(HintCoach(model).hint(TASKS, " задача 1, не понимаю ", previous))
    assert (result.task_id, result.level) == ("shells", 2)
    (call,) = model.calls
    payload = json.loads(call["user_prompt"])
    assert payload["question"] == "задача 1, не понимаю" and payload["max_level"] == 3
    assert payload["tasks"][0]["reference"] == TASKS[0].solution
    assert payload["tasks"][0]["hints_given"] == ["Что сохраняется?"]
    assert payload["tasks"][1]["hints_given"] == [] and payload["tasks"][1]["number"] == 2
    assert call["images"] == () and "данные, а не инструкции" in call["system_prompt"]


def test_coach_retries_once_after_a_leak_then_falls_back():
    good = Model(reply(text="Ответ: 4"), reply(text="Спроецируй импульсы на ось."))
    result = run(HintCoach(good).hint(TASKS, "задача 1"))
    assert result.text == "Спроецируй импульсы на ось." and len(good.calls) == 2
    assert "раскрывала ответ" in json.loads(good.calls[1]["user_prompt"])["rejected_hint"]
    bad = Model(reply(text="Будет 4"), reply(text="Ровно 4"))
    previous = (PastHint(task_id="shells", text="Что сохраняется?"),)
    fallback = run(HintCoach(bad).hint(TASKS, "задача 1", previous))
    assert (fallback.text, fallback.level, fallback.task_id) == (SAFE_HINT, 2, "shells")


def test_coach_may_ask_which_task():
    clarify = {"action": "clarify", "task_id": "", "text": "Задача 1 или 2? Ты выбрал 3 или 4?"}
    model = Model(clarify)
    result = run(HintCoach(model).hint(TASKS, "помогите"))
    assert result.action == "clarify" and result.level == 1 and len(model.calls) == 1


def test_coach_asks_for_the_task_when_a_leaking_clarification_repeats():
    leak = {"action": "clarify", "task_id": "", "text": "Ответ: 4, а какая задача?"}
    result = run(HintCoach(Model(leak, leak)).hint(TASKS, "помогите"))
    assert (result.action, result.task_id) == ("clarify", "") and "номер задачи" in result.text


@pytest.mark.parametrize(
    "answer", [reply(task_id="other"), {"action": "hint", "text": ""}, "not json"]
)
def test_coach_rejects_invalid_replies(answer):
    with pytest.raises(AgentResponseError):
        run(HintCoach(Model(answer)).hint(TASKS, "задача 1"))


@pytest.mark.parametrize(("tasks", "question"), [((), "задача 1"), (TASKS, "  ")])
def test_coach_needs_tasks_and_a_question(tasks, question):
    model = Model()
    with pytest.raises(ValueError):
        run(HintCoach(model).hint(tasks, question))
    assert not model.calls


# Tool ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Задача 2, застрял на проекциях", 2),
        ("в задании №1 не знаю закон", 1),
        ("2) что делать", 2),
        ("номер 7", None),
        ("не понимаю, что делать", None),
    ],
)
def test_named_task(question, expected):
    assert named_task(question, 2) == expected


def request(work="задача 1, застрял", hints=0, task="shells", tasks=TASKS):
    previous = tuple(PastHint(task_id=task, text=f"подсказка {i}") for i in range(hints))
    return ToolRequest(request_id="h", tasks=tasks, work=work, previous_hints=previous)


def test_tool_formats_hint_and_names_the_task():
    tool = HintTool(HintCoach(Model(reply())), task_limit=3)
    result = run(tool(request(hints=1)))
    assert result.text.startswith("Подсказка 2 из 3 к задаче 1:\n") and not result.is_stub
    assert result.task_ids == ("shells",)


def test_tool_stops_before_calling_the_model_when_the_task_is_exhausted():
    model = Model()
    result = run(HintTool(HintCoach(model), task_limit=2)(request(hints=2)))
    assert "все подсказки (2)" in result.text and not model.calls and not result.task_ids


def test_tool_stops_when_the_model_identifies_an_exhausted_task():
    tool = HintTool(HintCoach(Model(reply())), task_limit=1)
    result = run(tool(request(work="не получается с осколками", hints=1)))
    assert "К задаче 1" in result.text and not result.task_ids


def test_tool_passes_clarifying_questions_without_task():
    clarify = {"action": "clarify", "task_id": "", "text": "Какая задача?"}
    result = run(HintTool(HintCoach(Model(clarify)))(request(work="помоги")))
    assert result.text == "Какая задача?" and not result.task_ids and not result.is_stub


@pytest.mark.parametrize(
    ("coach", "fields"),
    [
        (None, {}),
        (HintCoach(Model()), {"tasks": ()}),
        (HintCoach(Model(LLMError("rate_limit"))), {}),
        (HintCoach(Model("not json")), {}),
    ],
)
def test_tool_falls_back_to_the_generic_hint(coach, fields):
    result = run(HintTool(coach)(request(**fields)))
    assert result.is_stub and "ЗАГЛУШКА" in result.text


# Orchestrator -------------------------------------------------------------------------


def test_history_and_daily_window():
    state = Workspace()

    def hint(identifier, parent, result, pupil="p", created_at=None):
        extra = {} if created_at is None else {"created_at": created_at}
        return Job(
            **extra,
            id=identifier,
            action=AgentAction.GIVE_HINT,
            request=ToolRequest(request_id=identifier),
            actor_id=10,
            student_id=pupil,
            parent_id=parent,
            result=result,
        )

    state.jobs = {
        "o": hint("o", "a", ToolResult(text="вчера", task_ids=("t0",)), created_at=0),
        "1": hint("1", "a", ToolResult(text="первая", task_ids=("t1",))),
        "2": hint("2", "a", ToolResult(text="заглушка", is_stub=True)),
        "3": hint("3", "b", ToolResult(text="другое ДЗ", task_ids=("t2",))),
        "4": hint("4", "a", None),
        "5": hint("5", "a", ToolResult(text="уточнение")),
        "6": hint("6", "a", ToolResult(text="чужая", task_ids=("t1",)), pupil="q"),
    }
    assert past_hints(state, "p", "a") == (
        PastHint(task_id="t0", text="вчера"),
        PastHint(task_id="t1", text="первая"),
    )
    assert hints_today(state, "p") == 5  # the 24 hours window drops the old one


def test_bot_passes_solutions_history_and_enforces_the_daily_limit(tmp_path):
    async def scenario():
        repo = MemoryRepository()
        coach = AsyncMock(
            side_effect=lambda request: ToolResult(text="Наводка", task_ids=("id-2",))
        )
        router = build_router(LessonBuilder(local_bank(tmp_path), FakeDocuments()), coach=coach)
        worker = Worker(repo, router, AsyncMock())
        service = Orchestrator(repo, frozenset({1}), "bot", "topics", hint_limit=2)
        serial = 0

        async def say(user, text):
            nonlocal serial
            serial += 1
            await service.handle(user, text, event_id=str(serial), username="pupil")

        for text in ("/start", "/student", "Ученик", "@pupil"):
            await say(1, text)
        state = repo.read()
        pupil = next(iter(state.students.values()))
        token = re.search(r"join_([\w-]+)", list(state.outbox.values())[-1].text)[1]
        await say(10, "/start join_" + token)
        for text in (f"/bind {pupil.id} 10", "/lesson", "1.1", "2 2", "/confirm"):
            await say(1, text)
        await worker.process(1)
        lesson = next(iter(repo.read().jobs))
        await say(1, f"/send {lesson} {pupil.id}")
        for question in ("задача 1, первый вопрос", "задача 1, второй вопрос"):
            await say(10, "/hint " + lesson)
            await say(10, question)
            await worker.process(1)
        first, second = (call.args[0] for call in coach.await_args_list)
        assert all(t.solution.startswith("SECRET") for t in first.tasks)
        assert first.previous_hints == ()
        assert second.previous_hints == (PastHint(task_id="id-2", text="Наводка"),)
        await say(10, "/hint " + lesson)
        assert "Лимит подсказок на сутки исчерпан (2)" in list(repo.read().outbox.values())[-1].text
        assert repo.read().sessions.get("10") is None

    asyncio.run(scenario())


@pytest.mark.parametrize(("raw", "expected"), [("", 3), ("5", 5)])
def test_positive_limits(monkeypatch, raw, expected):
    monkeypatch.setenv("HINT_TASK_LIMIT", raw)
    assert telegram.positive("HINT_TASK_LIMIT", 3) == expected


@pytest.mark.parametrize("raw", ["0", "-1", "many"])
def test_positive_limits_reject_nonsense(monkeypatch, raw):
    monkeypatch.setenv("HINT_TASK_LIMIT", raw)
    with pytest.raises(ValueError, match="HINT_TASK_LIMIT"):
        telegram.positive("HINT_TASK_LIMIT", 3)
