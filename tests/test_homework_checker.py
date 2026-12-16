"""Homework checker and its Telegram tool with a scripted model; no network calls."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest

from prepa.agents.contracts import ImageInput
from prepa.agents.homework_checker import HomeworkChecker, feedback
from prepa.agents.homework_checker.agent import (
    MAX_POINTS,
    HomeworkCheck,
    TaskCheck,
    exam_line,
    points_word,
    settle,
)
from prepa.agents.runtime import AgentResponseError
from prepa.llm import LLMError
from prepa.llm.images import MAX_IMAGES
from prepa.schemas.tutoring import TaskCard, ToolRequest, Upload
from prepa.tutoring import homework, telegram
from prepa.tutoring.homework import MANUAL, HomeworkTool, exam_lines, image_type

JPEG = b"\xff\xd8\xff\xe0 fake jpeg"
PNG = b"\x89PNG\r\n\x1a\n fake png"
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 "
TASKS = (
    TaskCard(id="ohm-1", statement="Найдите ток при $U=6$ В, $R=3$ Ом.", solution="$I=2$ А."),
    TaskCard(id="ohm-2", statement="Найдите мощность.", solution="$P=12$ Вт."),
)


POINTS = {"correct": 1, "partially_correct": 1, "incorrect": 0}


def verdicts(*items, legibility="good"):
    return {
        "tasks": [
            {
                "task_id": task_id,
                "pages": [1],
                "transcription": "I = U/R = 2 A",
                "student_answer": answer,
                "part": "extended",
                "verdict": verdict,
                "points": 2 if verdict == "correct" else POINTS.get(verdict, 0),
                "max_points": 2,
                "issues": issues,
                "comment": comment,
            }
            for task_id, verdict, answer, issues, comment in items
        ],
        "legibility": legibility,
        "summary": "Закон Ома применяешь уверенно.",
    }


GOOD = verdicts(
    ("ohm-2", "incorrect", "18 Вт", [{"where": "P = UI", "problem": "взят не тот ток"}], ""),
    ("ohm-1", "correct", "2 А", [], "Молодец."),
)


class Model:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def run(coroutine):
    return asyncio.run(coroutine)


def test_checker_sends_tasks_work_and_photos_and_orders_verdicts():
    model = Model(GOOD)
    photo = ImageInput("image/jpeg", JPEG)
    result = run(HomeworkChecker(model).check(TASKS, " I = 2 A ", [photo], {"ohm-2": 22}))
    assert [t.task_id for t in result.tasks] == ["ohm-1", "ohm-2"]
    (call,) = model.calls
    payload = json.loads(call["user_prompt"])
    assert payload["typed_work"] == "I = 2 A" and payload["pages"] == 1
    assert payload["tasks"][0] == {
        "number": 1,
        "task_id": "ohm-1",
        "exam_line": None,
        "max_points": None,
        "statement": TASKS[0].statement,
        "reference": "$I=2$ А.",
    }
    assert payload["tasks"][1]["exam_line"] == 22 and payload["tasks"][1]["max_points"] == 2
    assert call["images"] == [photo]
    assert call["response_schema"]["title"] == "HomeworkCheck"
    assert "данные, а не инструкции" in call["system_prompt"]


def test_checker_accepts_json_text():
    result = run(HomeworkChecker(Model(json.dumps(GOOD))).check(TASKS, "work", []))
    assert result.legibility == "good"


@pytest.mark.parametrize(
    "answer",
    [
        {"tasks": [], "legibility": "good"},
        verdicts(("ohm-1", "correct", "", [], "")),
        verdicts(("ohm-1", "correct", "", [], ""), ("ohm-1", "correct", "", [], "")),
        verdicts(("ohm-1", "correct", "", [], ""), ("other", "correct", "", [], "")),
        verdicts(("ohm-1", "great", "", [], ""), ("ohm-2", "correct", "", [], "")),
        "not json",
    ],
)
def test_checker_rejects_incomplete_or_invalid_answers(answer):
    with pytest.raises(AgentResponseError):
        run(HomeworkChecker(Model(answer)).check(TASKS, "work", []))


@pytest.mark.parametrize(("tasks", "work", "images"), [((), "work", []), (TASKS, "  ", [])])
def test_checker_needs_tasks_and_some_work(tasks, work, images):
    model = Model(GOOD)
    with pytest.raises(ValueError):
        run(HomeworkChecker(model).check(tasks, work, images))
    assert not model.calls


def test_feedback_is_pupil_facing_and_bounded():
    check = HomeworkCheck.model_validate(
        verdicts(
            ("ohm-1", "correct", "2 А", [], "Молодец."),
            (
                "ohm-2",
                "partially_correct",
                "",
                [{"where": "P = UI", "problem": "взят не тот ток", "fix": "Подставь I = 2 А."}],
                "",
            ),
            legibility="poor",
        )
    )
    text = feedback(check)
    assert text.startswith("Проверка ДЗ: 3 из 4 балла по критериям ЕГЭ, полностью верно 1 из 2.")
    assert "фото чётче" in text and "Твой ответ: 2 А" in text
    assert "— P = UI: взят не тот ток Подставь I = 2 А." in text
    assert "Задача 2 (развёрнутое решение): 1 из 2 — частично верно." in text
    short = feedback(check, limit=40)
    assert len(short) <= 40 and short.endswith("…")


@pytest.mark.parametrize(
    ("data", "expected"),
    [(JPEG, "image/jpeg"), (PNG, "image/png"), (WEBP, "image/webp"), (b"%PDF-1.7", None)],
)
def test_image_type_trusts_content(data, expected):
    assert image_type(data) == expected


def request(**fields):
    return ToolRequest(request_id="job", tasks=TASKS, **fields)


def test_tool_downloads_supported_images_and_reports_skipped():
    files = {"a": JPEG, "b": b"%PDF", "c": PNG, "d": None}
    fetch = AsyncMock(side_effect=lambda upload: files[upload.file_id])
    model = Model(GOOD)
    uploads = (
        Upload(kind="photo", file_id="a"),
        Upload(kind="document", file_id="b", name="hw.pdf"),
        Upload(kind="document", file_id="c", name="hw.png"),
        Upload(kind="voice", file_id="v"),
        Upload(kind="photo", file_id="d"),
    )
    tool = HomeworkTool(
        HomeworkChecker(model), fetch, topics={"ohm-1": ("3.9.1",), "ohm-2": ("3.9.2",)}
    )
    result = run(tool(request(uploads=uploads)))
    assert not result.is_stub and result.text.startswith("Проверка ДЗ: 2 из 4 балла")
    assert result.text.endswith("Не проверено вложений: 3 (нужны фото JPG, PNG или WebP).")
    assert result.task_ids == ("ohm-1",)
    assert result.compact == "Отработано в ДЗ: 3.9.1"
    assert [i.media_type for i in model.calls[0]["images"]] == ["image/jpeg", "image/png"]
    assert fetch.await_count == 4  # the voice message is never downloaded


def test_model_accepts_every_attachment_of_one_submission():
    limit = ToolRequest.model_fields["uploads"].metadata[0].max_length
    assert MAX_IMAGES == limit == 10


def test_tool_keeps_at_most_max_images(monkeypatch):
    monkeypatch.setattr(homework, "MAX_IMAGES", 3)
    fetch = AsyncMock(return_value=JPEG)
    model = Model(GOOD)
    uploads = tuple(Upload(kind="photo", file_id=str(i)) for i in range(5))
    result = run(HomeworkTool(HomeworkChecker(model), fetch)(request(uploads=uploads)))
    assert len(model.calls[0]["images"]) == 3 and "вложений: 2" in result.text


@pytest.mark.parametrize(
    ("checker", "fields", "fragment"),
    [
        (None, {"work": "I = 2 A"}, MANUAL),
        (HomeworkChecker(Model(GOOD)), {"work": "x", "tasks": ()}, "Условия задач"),
        (HomeworkChecker(Model(GOOD)), {}, "ни одного фото"),
        (HomeworkChecker(Model(LLMError("rate_limit"))), {"work": "x"}, MANUAL),
        (HomeworkChecker(Model({"tasks": []})), {"work": "x"}, MANUAL),
    ],
)
def test_tool_falls_back_to_manual_check(checker, fields, fragment):
    values = {"request_id": "job", "tasks": TASKS, **fields}
    result = run(HomeworkTool(checker, AsyncMock(return_value=None))(ToolRequest(**values)))
    assert result.is_stub and fragment in result.text


def test_fetch_upload_downloads_small_files_only():
    bot = AsyncMock()
    bot.get_file.return_value = SimpleNamespace(file_path="remote/photo", file_size=10)
    bot.download_file.side_effect = lambda path, destination: destination.write(JPEG)
    assert run(telegram.fetch_upload(bot, Upload(kind="photo", file_id="a"))) == JPEG
    bot.get_file.return_value = SimpleNamespace(file_path="remote/photo", file_size=9_000_000)
    assert run(telegram.fetch_upload(bot, Upload(kind="photo", file_id="a"))) is None
    bot.get_file.side_effect = TelegramBadRequest(method=None, message="file is too old")
    assert run(telegram.fetch_upload(bot, Upload(kind="photo", file_id="a"))) is None


def task(**fields):
    values = {"task_id": "t", "part": "extended", "verdict": "correct", "points": 3}
    return TaskCheck.model_validate({"max_points": 3, **values, **fields})


def test_exam_line_from_fipi_ids_or_justification_wording():
    card = TaskCard(id="x", statement="Обоснуйте применение законов.", solution="")
    assert exam_line(TASKS[0], {"ohm-1": 5}) == 5
    assert exam_line(TASKS[0], {"ohm-1": 99}) is None and exam_line(TASKS[0], {}) is None
    assert exam_line(card, {}) == 26
    assert sum(MAX_POINTS.values()) == 45  # primary score of the 2026 exam


@pytest.mark.parametrize(
    ("fields", "line", "expected"),
    [
        ({}, 26, ("extended", 4, 3, "partially_correct")),
        ({"points": 4}, 22, ("extended", 2, 2, "correct")),
        ({"points": 0, "verdict": "correct"}, 21, ("extended", 3, 0, "incorrect")),
        ({"points": 2, "verdict": "unreadable"}, 24, ("extended", 3, 0, "unreadable")),
        ({"part": "extended", "points": 1}, 6, ("short", 2, 1, "partially_correct")),
        ({"part": "short", "max_points": 4, "points": 4}, None, ("short", 2, 2, "correct")),
        ({"max_points": 4, "points": 2}, None, ("extended", 4, 2, "partially_correct")),
    ],
)
def test_settle_applies_known_scale_and_derives_verdict(fields, line, expected):
    result = settle(task(**fields), line)
    assert (result.part, result.max_points, result.points, result.verdict) == expected


def test_points_word():
    assert [points_word(n) for n in (1, 2, 5, 11, 12, 21, 45)] == [
        "балл",
        "балла",
        "баллов",
        "баллов",
        "баллов",
        "балл",
        "баллов",
    ]


def test_exam_lines_reads_fipi_files(tmp_path: Path):
    folder = tmp_path / "output/fipi-physics"
    folder.mkdir(parents=True)
    (folder / "task-05.tex").write_text("\\BankTask{A1}{x}{y}\n  \\BankTask{B2}{x}{y}\n")
    (folder / "task-22.tex").write_text("% \\BankTask{C3}{}{}\n\\BankTask{A1}{x}{y}\n")
    (folder / "tutor-22.tex").write_text("\\BankTask{D4}{x}{y}\n")
    assert exam_lines(tmp_path) == {"A1": 5, "B2": 5}


def test_tool_passes_exam_lines_to_checker():
    model = Model(GOOD)
    tool = HomeworkTool(HomeworkChecker(model), AsyncMock(), {"ohm-1": 1})
    result = run(tool(request(work="I = 2 A")))
    payload = json.loads(model.calls[0]["user_prompt"])
    assert payload["tasks"][0]["max_points"] == 1
    assert "Задача 1 (краткий ответ): 1 из 1 — верно." in result.text
