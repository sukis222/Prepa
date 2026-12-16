"""Cross-tool contracts exercised through the tutoring commands and durable job queue."""

import asyncio
import base64
from itertools import count
from unittest.mock import AsyncMock

import pytest
from test_tutoring import MemoryRepository, local_bank

from prepa.agents.orchestrator.router import AgentAction
from prepa.documents.delivery import Attachment
from prepa.schemas.tutoring import ToolResult, Upload
from prepa.tutoring.assessment import AssessmentBuilder
from prepa.tutoring.catalog import BankDocuments, LessonBuilder, LocalCatalog
from prepa.tutoring.orchestrator import Orchestrator, enqueue
from prepa.tutoring.state import Pupil, Workspace
from prepa.tutoring.summary import TutorSummarizer
from prepa.tutoring.tools import build_router
from prepa.tutoring.topics import TopicMenu
from prepa.tutoring.worker import Worker


@pytest.fixture
def classroom(tmp_path, monkeypatch):
    catalog = local_bank(tmp_path)
    style = tmp_path / "knowledge/physics/tex"
    style.mkdir(parents=True)
    (style / "physics-textbook.sty").touch()
    docs = BankDocuments(tmp_path)

    async def compile_source(source, request_id, version, name):
        return Attachment(name + ".pdf", source.encode())

    monkeypatch.setattr(docs, "_compile", compile_source)
    repo = MemoryRepository()
    state = Workspace()
    for user, pupil in ((10, "anna"), (20, "boris")):
        state.students[pupil] = Pupil(id=pupil, name=pupil, username=pupil, user_id=user)
        repo.bindings[user] = (1, pupil)
    repo.states[1] = state.model_dump(mode="json")
    router = build_router(
        LessonBuilder(catalog, docs),
        examiner=AssessmentBuilder(catalog, docs),
        summarizer=TutorSummarizer(),
    )
    worker = Worker(repo, router, AsyncMock())
    service = Orchestrator(repo, frozenset({1}), "test_bot", "topics")
    events = count()

    async def say(text, user=1, **kwargs):
        await service.handle(user, text, event_id=str(next(events)), **kwargs)

    async def draft(command, transcript=None):
        await say(command)
        if transcript is not None:
            await say(transcript)
        assert await worker.process(1)
        job = list(repo.read().jobs.values())[-1]
        assert job.status == "ready" and job.result is not None
        return job

    return repo, say, draft


def test_topic_buttons_fill_existing_lesson_dialog(classroom, tmp_path):
    repo, _, _ = classroom
    catalog = LocalCatalog(tmp_path)
    service = Orchestrator(repo, frozenset({1}), "test_bot", TopicMenu.from_catalog(catalog))

    async def scenario():
        events = count()

        async def say(text):
            await service.handle(1, text, event_id=f"topics:{next(events)}")
            return list(repo.read().outbox.values())[-1]

        start = await say("/lesson")
        overview = await say(dict(start.buttons)["Темы"])
        assert "Гидравлика" not in overview.text
        section = await say(dict(overview.buttons)["Раздел 1"])
        topic = await say(dict(section.buttons)["Гидравлика"])
        counts = await say(dict(topic.buttons)["Выбрать эту тему"])
        assert "Гидравлика" in counts.text
        preview = await say("2 1")
        assert "Гидравлика" in preview.text
        assert not repo.read().jobs
        await say(dict(preview.buttons)["Подтвердить"])
        (job,) = repo.read().jobs.values()
        assert job.request.topic == "1.1"
        assert len(catalog.candidates(job.request.topic)) >= 3

    asyncio.run(scenario())


def test_student_card_context_and_homework_status(classroom):
    repo, say, _ = classroom

    async def scenario():
        def latest():
            return list(repo.read().outbox.values())[-1]

        await say("/help")
        assert [label for label, _ in latest().buttons] == [
            "Составить занятие",
            "Проверочные",
            "Отправить транскрибацию",
            "Ученики",
            "Статус",
            "История",
        ]
        await say("/students")
        assert dict(latest().buttons)["Добавить ученика"] == "/student"
        await say(dict(latest().buttons)["anna"])
        assert "Выданного домашнего задания пока нет" in latest().text
        add = dict(latest().buttons)["Добавить контекст"]
        await say(add, user=20)
        assert not repo.read().sessions
        await say(add)
        await say("Пройдено: 1.1")
        assert repo.read().students["anna"].compact == "Пройдено: 1.1"
        assert repo.read().students["boris"].compact == ""
        await say(dict(latest().buttons)["Посмотреть контекст"])
        assert len(latest().files) == 2 and not latest().transient

        async with repo.transaction(1) as unit:
            anna = enqueue(unit.state, 1, AgentAction.BUILD_LESSON, topic="Гидравлика")
            boris = enqueue(unit.state, 1, AgentAction.BUILD_LESSON, topic="Механика")
            for lesson, pupil in ((anna, "anna"), (boris, "boris")):
                lesson.result = ToolResult(text="Готово", homework_ids=("id-0",))
                lesson.status, lesson.published_to = "ready", pupil
            anna.delivered_to_student = True

        await say("/status")
        assert "anna — Гидравлика" in latest().text and "boris" not in latest().text
        await say("/pupil anna")
        assert "Ещё не отправлено на проверку" in latest().text
        await say(f"/submit {anna.id}", user=10)
        await say("Решение", user=10)
        await say("/status")
        assert "anna — Гидравлика" in latest().text
        await say("/done", user=10)
        await say("/pupil anna")
        assert "На проверке" in latest().text
        await say("/status")
        assert "Учеников с несданным текущим ДЗ нет" in latest().text
        await say("/history")
        assert any(command == f"/result {anna.id}" for _, command in latest().buttons)

    asyncio.run(scenario())


def test_returned_homework_accepts_another_attempt(classroom):
    repo, say, _ = classroom

    async def scenario():
        async with repo.transaction(1) as unit:
            lesson = enqueue(unit.state, 1, AgentAction.BUILD_LESSON, topic="1.1")
            lesson.status, lesson.published_to, lesson.delivered_to_student = "ready", "anna", True
            lesson.result = ToolResult(text="ДЗ", homework_ids=("id-0",))
            first = enqueue(
                unit.state,
                10,
                AgentAction.CHECK_HOMEWORK,
                student_id="anna",
                parent_id=lesson.id,
            )
            first.status, first.result = "ready", ToolResult(text="Допиши единицы измерения.")

        await say(f"/revise {first.id}")
        pupil_notes = [item for item in repo.read().outbox.values() if item.recipient == 10]
        assert "Допиши единицы измерения." in pupil_notes[-1].text
        assert dict(pupil_notes[-1].buttons)["Сдать повторно"] == f"/submit {lesson.id}"
        await say("/status", user=10)
        assert "На доработке" in list(repo.read().outbox.values())[-1].text
        await say("", user=10, uploads=(Upload(kind="photo", file_id="new-photo"),))
        await say("/done", user=10)
        retry = list(repo.read().jobs.values())[-1]
        assert retry.id != first.id and retry.parent_id == lesson.id
        assert retry.status == "queued" and retry.request.uploads[0].file_id == "new-photo"
        assert any(
            "Работа поступила" in notice.text and notice.recipient == 1
            for notice in repo.read().outbox.values()
        )
        await say("/status", user=10)
        assert "На проверке" in list(repo.read().outbox.values())[-1].text

    asyncio.run(scenario())


@pytest.mark.parametrize("from_button", [False, True])
def test_transcript_file_waits_for_explicit_pupil_choice(classroom, from_button):
    repo, say, _ = classroom

    async def scenario():
        if from_button:
            await say("/help")
            menu = dict(list(repo.read().outbox.values())[-1].buttons)
            await say(menu["Отправить транскрибацию"])
            assert repo.read().sessions["1"].step == "summary_upload"
            await say("", uploads=(Upload(kind="document", file_id="wrong", name="lesson.pdf"),))
            assert repo.read().sessions["1"].step == "summary_upload"

        await say("", uploads=(Upload(kind="document", file_id="first", name="class.srt"),))
        picker = dict(list(repo.read().outbox.values())[-1].buttons)
        assert {"anna", "boris", "Отмена"} == set(picker)
        assert not repo.read().jobs
        await say(picker["boris"], user=10)
        assert not repo.read().jobs
        await say(picker["Отмена"])
        await say(
            "Файл занятия",
            uploads=(Upload(kind="document", file_id="second", name="recording.VTT"),),
        )
        current_picker = dict(list(repo.read().outbox.values())[-1].buttons)
        await say(picker["anna"])
        assert not repo.read().jobs
        assert repo.read().sessions["1"].step == "summary_pick"
        await say(current_picker["boris"])
        await say(current_picker["boris"])
        (job,) = repo.read().jobs.values()
        assert job.student_id == "boris"
        assert job.request.work == ""
        assert job.request.uploads[0].file_id == "second"
        assert "1" not in repo.read().sessions
        assert all(not pupil.journal for pupil in repo.read().students.values())

    asyncio.run(scenario())


def test_role_labelled_transcript_skips_router_and_enriches_only_chosen_pupil(classroom):
    repo, say, draft = classroom

    async def scenario():
        llm = AsyncMock()
        service = Orchestrator(repo, frozenset({1}), "test_bot", "topics", llm)
        await service.handle(
            1,
            "Учитель: Разобрали законы Ньютона.\nУченик: Я путаю силу тяжести и вес.",
            event_id="transcript-without-pupil",
        )
        llm.generate.assert_not_awaited()
        picker = dict(list(repo.read().outbox.values())[-1].buttons)
        assert not repo.read().jobs
        note = await draft(picker["boris"])
        assert "Пройдено: законы Ньютона" in note.result.compact
        assert "Трудности:" in note.result.compact
        assert not repo.read().students["boris"].journal
        await say("/confirm_summary " + note.id)
        saved = repo.read().students
        assert len(saved["boris"].journal) == 1
        assert saved["boris"].compact == note.result.compact
        assert saved["anna"].journal == [] and saved["anna"].compact == ""

    asyncio.run(scenario())


@pytest.mark.parametrize("with_summary", [False, True])
def test_confirmed_homework_enriches_only_the_assigned_pupil(classroom, with_summary):
    repo, say, draft = classroom

    async def scenario():
        async with repo.transaction(1) as unit:
            lesson = enqueue(unit.state, 1, AgentAction.BUILD_LESSON, topic="1.1")
            lesson.status, lesson.published_to = "ready", "anna"
            lesson.result = ToolResult(text="Занятие", homework_ids=("id-0",))
        if with_summary:
            note = await draft(
                "/summary anna", "Учитель: Разобрали 1.1.\nУченик: Я разделила силу на площадь."
            )
            assert note.parent_id == lesson.id
            await say("/confirm_summary " + note.id)
        await say(f"/submit {lesson.id}", user=10)
        await say("Сила делится на площадь.", user=10)
        await say("/done", user=10)
        async with repo.transaction(1) as unit:
            submission = next(
                job for job in unit.state.jobs.values() if job.action == AgentAction.CHECK_HOMEWORK
            )
            submission.status = "ready"
            submission.result = ToolResult(
                text="Задача решена верно.", compact="Отработано в ДЗ: 1.1", task_ids=("id-0",)
            )
        await say("/approve " + submission.id)
        await say("/approve " + submission.id)
        state = repo.read()
        assert state.jobs[submission.id].teacher_verdict == "Задача решена верно."
        assert len(state.students["anna"].journal) == 1
        if with_summary:
            assert state.students["anna"].compact == "Пройдено: 1.1"
        else:
            assert "Задача решена верно." in state.students["anna"].journal[0]
            assert state.students["anna"].compact == "Отработано в ДЗ: 1.1"
        assert state.students["boris"].journal == []
        assert state.students["boris"].compact == ""
        assessment = await draft("/assessment anna 1")
        assert assessment.result.lesson_ids and "id-0" not in assessment.result.lesson_ids

    asyncio.run(scenario())


def test_confirmed_summary_drives_only_its_pupils_assessment(classroom):
    repo, say, draft = classroom

    async def scenario():
        note = await draft(
            "/summary anna", "Учитель: Разобрали гидравлику.\nУченик: Путаю единицы давления."
        )
        assert "Путаю единицы давления" in note.result.summary
        before = await draft("/assessment anna")
        assert not before.result.files

        await say("/summary_text " + note.id)
        await say("Проработали гидравлику, ученик путает единицы.")
        await say("Пройдено: 1.1\nПлан: 1.13")
        assert repo.read().students["anna"].compact == ""
        await say("/confirm_summary " + note.id)
        assert not (await draft("/assessment boris")).result.files

        test = await draft("/assessment anna 3")
        assert len(test.result.lesson_ids) == 3 and "different" not in test.result.lesson_ids
        await say(f"/send {test.id} boris")
        assert not repo.read().jobs[test.id].published_to
        await say(f"/send {test.id} anna")
        await say("/result " + test.id, user=20)
        received = [n for n in repo.read().outbox.values() if n.files and n.recipient in (10, 20)]
        assert len(received) == 1 and received[0].recipient == 10
        assert [f.audience for f in received[0].files] == ["student"]
        assert b"SECRET-ANSWER" not in base64.b64decode(received[0].files[0].content_base64)
        teacher_file = next(f for f in test.result.files if f.audience == "teacher")
        assert b"SECRET-ANSWER" in base64.b64decode(teacher_file.content_base64)

    asyncio.run(scenario())


def test_older_summary_cannot_overwrite_a_confirmed_revision(classroom):
    repo, say, draft = classroom

    async def scenario():
        first = await draft("/summary anna", "Ученик: Я путаю силу и давление.")
        later = await draft(
            "/summary anna",
            "Учитель: Разобрали давление. В следующий раз обсудим гидравлику.\n"
            "Ученик: Я не понимаю единицы давления.",
        )
        await say("/confirm_summary " + later.id)
        saved = repo.read().students["anna"]
        assert len(saved.journal) == 1 and "единицы" in saved.compact
        await say("/confirm_summary " + first.id)
        assert not repo.read().jobs[first.id].approved
        assert repo.read().students["anna"] == saved

        assessment = await draft("/assessment anna 1")
        assert assessment.result.lesson_ids == ("different",)
        next_note = await draft("/summary anna", "Ученик: Я научился переводить единицы.")
        await say("/summary_text " + next_note.id)
        await say("Исправление темы занятия.")
        await say("Пройдено: 1.1")
        await say("/confirm_summary " + next_note.id)
        await say(f"/send {assessment.id} anna")
        assert not repo.read().jobs[assessment.id].published_to

    asyncio.run(scenario())


def test_pending_assessment_cannot_reissue_cards_even_with_new_ids(classroom, tmp_path):
    repo, say, draft = classroom

    async def scenario():
        async with repo.transaction(1) as unit:
            unit.state.students["anna"].compact = "Пройдено: 1.1"
        first = await draft("/assessment anna 3")
        bank = tmp_path / "output/topics/task-1-1.tex"
        bank.write_text(
            bank.read_text(encoding="utf-8").replace("{id-", "{alias-"), encoding="utf-8"
        )
        pending = await draft("/assessment anna 3")
        assert len(first.result.lesson_ids) == len(pending.result.lesson_ids) == 3
        assert set(first.result.lesson_ids).isdisjoint(pending.result.lesson_ids)
        assert [t.statement for t in first.result.lesson_tasks] == [
            t.statement for t in pending.result.lesson_tasks
        ]
        await say(f"/send {first.id} anna")
        await say(f"/send {pending.id} anna")
        assert repo.read().jobs[pending.id].published_to == ""
        fresh = await draft("/assessment anna 3")
        assert {t.statement for t in fresh.result.lesson_tasks}.isdisjoint(
            t.statement for t in first.result.lesson_tasks
        )
        assert len(fresh.result.lesson_tasks) == 3
        await say(f"/send {fresh.id} anna")
        depleted = await draft("/assessment anna")
        assert not depleted.result.files
        assert "0" in depleted.result.text
        buttons = list(repo.read().outbox.values())[-1].buttons
        assert ("Меню", "/help") not in buttons
        assert not any(command.startswith(("/send", "/choose")) for _, command in buttons)

    asyncio.run(scenario())


def test_revising_an_old_draft_never_confirms_half_an_edit(classroom):
    repo, say, draft = classroom

    async def scenario():
        old = await draft("/summary anna", "Ученик: Я путаю силу и давление.")
        later = await draft("/summary anna", "Ученик: Я путаю ток и напряжение.")
        last = await draft("/summary anna", "Ученик: Не понимаю единицы температуры.")
        await say("/confirm_summary " + later.id)
        saved = repo.read().students["anna"]

        await say("/summary_text " + old.id)
        await say("Исправленный итог первого урока.")
        await say("/confirm_summary " + old.id)
        assert not repo.read().jobs[old.id].approved
        assert repo.read().students["anna"] == saved
        await say("/cancel")
        await say("/confirm_summary " + old.id)
        assert repo.read().students["anna"] == saved

        # A third draft can update the profile between the two edit replies.
        await say("/summary_text " + last.id)
        await say("Уточнён итог третьего урока.")
        await say("Пройдено: давление")
        await say("/summary_text " + old.id)
        await say("Исправленный итог первого урока.")
        await say("/confirm_summary " + last.id)
        await say("Контекст, составленный до третьего урока.")
        await say("/confirm_summary " + old.id)
        assert not repo.read().jobs[old.id].approved
        assert repo.read().students["anna"].compact == "Пройдено: давление"

    asyncio.run(scenario())


def test_default_fifteen_mixes_last_confirmed_lesson_with_older_work(classroom, tmp_path):
    repo, say, draft = classroom
    for topic, prefix in (("1-1", "hydraulic"), ("1-13", "pressure")):
        bank = tmp_path / "output/topics" / f"task-{topic}.tex"
        bank.write_text(
            "\\begin{document}\n"
            + "\n".join(
                rf"\BankTask{{{prefix}-{i}}}{{Условие {prefix} {i}}}{{Ответ {i}}}"
                for i in range(16)
            ),
            encoding="utf-8",
        )

    async def confirm(code):
        note = await draft(
            "/summary anna", f"Учитель: Разобрали {code}.\nУченик: Я разделил силу на площадь."
        )
        await say("/confirm_summary " + note.id)
        assert repo.read().jobs[note.id].approved

    async def scenario():
        await confirm("1.1")
        await confirm("1.13")
        test = await draft("/assessment anna")
        assert test.request.lesson_count == 15
        assert test.request.recent_topics == "1.13"
        assert len(test.result.lesson_ids) == 15
        assert sum(key.startswith("pressure-") for key in test.result.lesson_ids) == 10

        # Revisiting an older topic changes the recent group even if the compact
        # profile already contains the topic and its lines stay in the old order.
        previous = repo.read().students["anna"].compact
        await confirm("1.1")
        assert repo.read().students["anna"].compact == previous
        reviewed = await draft("/assessment anna")
        assert sum(key.startswith("hydraulic-") for key in reviewed.result.lesson_ids) == 10
        assert not (await draft("/assessment boris")).result.files

    asyncio.run(scenario())
