"""Speech transcription, queue loops and lesson topic resolution; offline, no paid calls."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from prepa.llm import LLMError, speech
from prepa.tutoring import topic_resolution
from prepa.tutoring.topic_resolution import resolve_lesson_topics
from prepa.tutoring.worker import Worker


def run(coroutine):
    return asyncio.run(coroutine)


# Voice transcription ----------------------------------------------------------------------


def patch_http(monkeypatch, handler):
    real = httpx.AsyncClient
    seen = []

    def factory(**kwargs):
        def record(request):
            seen.append(request)
            return handler(request)

        return real(transport=httpx.MockTransport(record), **kwargs)

    monkeypatch.setattr(speech.httpx, "AsyncClient", factory)
    return seen


def test_transcription_returns_clean_text(monkeypatch):
    seen = patch_http(
        monkeypatch, lambda request: httpx.Response(200, json={"text": "  привет \n"})
    )
    assert run(speech.transcribe_audio("key", "voice.ogg", b"OggS")) == "привет"
    (request,) = seen
    assert request.url.path == "/v1/audio/transcriptions"
    assert request.headers["authorization"] == "Bearer key"
    body = request.content
    assert b'name="model"' in body and b"gpt-transcribe" in body and b'name="language"' in body
    assert b'filename="voice.ogg"' in body


@pytest.mark.parametrize("payload", [{"text": "   "}, {"text": None}, {}])
def test_transcription_rejects_empty_text(monkeypatch, payload):
    patch_http(monkeypatch, lambda request: httpx.Response(200, json=payload))
    with pytest.raises(ValueError, match="Empty transcription"):
        run(speech.transcribe_audio("key", "voice.ogg", b"OggS"))


def test_transcription_propagates_http_errors(monkeypatch):
    patch_http(monkeypatch, lambda request: httpx.Response(429, json={"error": {}}))
    with pytest.raises(httpx.HTTPStatusError):
        run(speech.transcribe_audio("key", "voice.ogg", b"OggS"))


# Queue loops survive a database outage -----------------------------------------------------


class Stop(Exception):
    pass


def loop_worker(monkeypatch, owners):
    repository = AsyncMock()
    repository.owners.side_effect = owners
    worker = Worker(repository, AsyncMock(), AsyncMock())
    naps = []

    async def sleep(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            raise Stop

    monkeypatch.setattr("prepa.tutoring.worker.asyncio.sleep", sleep)
    return worker, naps


def test_job_loop_retries_after_failures(monkeypatch, caplog):
    worker, naps = loop_worker(monkeypatch, [RuntimeError("db down"), [7], [7]])
    worker.process = AsyncMock(return_value=True)
    with pytest.raises(Stop):
        run(worker.run_jobs())
    assert naps == [2, 2, 2]
    assert worker.process.await_count == 2
    assert "queue unavailable" in caplog.text


def test_outbox_loop_polls_fast_only_while_busy(monkeypatch, caplog):
    worker, naps = loop_worker(monkeypatch, [RuntimeError("db down"), [7, 8], [7]])
    worker.flush = AsyncMock(side_effect=[True, False, False])
    with pytest.raises(Stop):
        run(worker.run_outbox())
    assert naps == [2, 0.1, 2]
    assert "outbox unavailable" in caplog.text


# Lesson topics against the catalogue --------------------------------------------------------


class Menu:
    def __init__(self, full_exam=True):
        self.full_exam = full_exam

    def lesson_chapters(self):
        return {"1": "Механика"}

    def lesson_options(self, chapters, exam_part):
        if chapters:
            return {"1.14.5": "Закон сохранения импульса", "1.14.6": "Закон сохранения энергии"}
        return {"1.14.5": "Закон сохранения импульса", "2.1": "Молекулярная физика"}

    def lesson_exam_options(self, exam_part):
        return {"ЕГЭ 22": "Задание 22"}

    def has_full_exam(self, part):
        return self.full_exam


def test_full_exam_parts_and_exam_numbers():
    result = run(resolve_lesson_topics(Menu(), ("Вторая часть ЕГЭ", "задание 22"), (), None, None))
    assert result.matched == {"Вторая часть ЕГЭ": "Вторая часть ЕГЭ", "ЕГЭ 22": "Задание 22"}
    missing = run(
        resolve_lesson_topics(Menu(full_exam=False), ("Первая часть ЕГЭ",), (), None, None)
    )
    assert missing.unresolved == ("Первая часть ЕГЭ",) and missing.suggestions == {}
    unknown = run(resolve_lesson_topics(Menu(), ("задание 5",), (), None, None))
    assert unknown.unresolved == ("задание 5",)


def test_ambiguous_phrase_offers_choices(monkeypatch):
    monkeypatch.setattr(
        topic_resolution, "match_lesson_options", lambda topic, options: list(options)
    )
    result = run(resolve_lesson_topics(Menu(), ("закон сохранения",), ("1",), None, None))
    assert result.unresolved == ("закон сохранения",)
    assert set(result.suggestions) == {"1.14.5", "1.14.6"}


def test_model_picks_a_topic_inside_the_chapter(monkeypatch):
    monkeypatch.setattr(topic_resolution, "match_lesson_options", lambda topic, options: [])
    choose = AsyncMock(side_effect=["1.14.6", None, LLMError("rate_limit")])
    monkeypatch.setattr(topic_resolution, "choose_lesson_topic", choose)
    llm = object()
    picked = run(resolve_lesson_topics(Menu(), ("сохранение энергии",), ("1", "9"), None, llm))
    assert picked.matched == {"1.14.6": "Закон сохранения энергии"}
    assert choose.await_args.args[2] == Menu().lesson_options(("1",), None)
    none = run(resolve_lesson_topics(Menu(), ("что-то",), ("1",), None, llm))
    failed = run(resolve_lesson_topics(Menu(), ("что-то",), ("1",), None, llm))
    assert none.unresolved == failed.unresolved == ("что-то",)
    assert none.suggestions == failed.suggestions == {}


def test_without_a_model_an_unknown_phrase_stays_unresolved(monkeypatch):
    monkeypatch.setattr(topic_resolution, "match_lesson_options", lambda topic, options: [])
    result = run(resolve_lesson_topics(Menu(), ("что-то",), ("1",), None, None))
    assert result.unresolved == ("что-то",) and result.matched == {}


# Homework: topics a pupil practised --------------------------------------------------------


class Catalog:
    def __init__(self, entries):
        self.entries = entries

    def topics(self):
        return self.entries


def test_homework_topics_read_only_numbered_topic_files(tmp_path):
    from prepa.tutoring.homework import homework_topics

    folder = tmp_path / "topics"
    folder.mkdir()
    card = folder / "task-1-14-5.tex"
    card.write_text("\\BankTask{A1}{x}{y}\n  \\BankTask{B2}{x}{y}\n", encoding="utf-8")
    other = tmp_path / "fipi" / "task-22.tex"
    other.parent.mkdir()
    other.write_text("\\BankTask{C3}{x}{y}\n", encoding="utf-8")
    catalog = Catalog(
        [
            ("1.14.5 Импульс", card),
            ("1.14.5 Импульс", card),
            ("ЕГЭ 22", other),
            ("Повторение без кода", card),
        ]
    )
    assert homework_topics(catalog) == {"A1": ("1.14.5",), "B2": ("1.14.5",)}


def test_practised_topics_are_capped_for_the_profile():
    from test_homework_checker import GOOD, TASKS, Model

    from prepa.agents.homework_checker import HomeworkChecker
    from prepa.schemas.tutoring import ToolRequest
    from prepa.tutoring.homework import HOMEWORK_PRACTICE, HomeworkTool

    codes = tuple(f"9.{i}.{j}" for i in range(40) for j in range(10))
    tool = HomeworkTool(HomeworkChecker(Model(GOOD)), AsyncMock(), topics={"ohm-1": codes})
    result = run(tool(ToolRequest(request_id="job", tasks=TASKS, work="I = 2 A")))
    lines = result.compact.splitlines()
    assert len(result.compact) <= 6000 and lines and len(lines) < len(codes)
    assert all(line.startswith(HOMEWORK_PRACTICE) for line in lines)
    assert result.task_ids == ("ohm-1",)
