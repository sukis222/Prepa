"""Cross-tool contracts exercised through the tutoring commands and durable job queue."""

import asyncio
import base64
from itertools import count
from unittest.mock import AsyncMock

import pytest
from test_tutoring import MemoryRepository, local_bank

from prepa.documents.delivery import Attachment
from prepa.tutoring.assessment import AssessmentBuilder
from prepa.tutoring.catalog import BankDocuments, LessonBuilder
from prepa.tutoring.orchestrator import Orchestrator
from prepa.tutoring.state import Pupil, Workspace
from prepa.tutoring.summary import TutorSummarizer
from prepa.tutoring.tools import build_router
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

    async def say(text, user=1):
        await service.handle(user, text, event_id=str(next(events)))

    async def draft(command, transcript=None):
        await say(command)
        if transcript is not None:
            await say(transcript)
        assert await worker.process(1)
        job = list(repo.read().jobs.values())[-1]
        assert job.status == "ready" and job.result is not None
        return job

    return repo, say, draft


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
        bank.write_text(bank.read_text().replace("{id-", "{alias-"))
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
        assert not list(repo.read().outbox.values())[-1].buttons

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
            )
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
