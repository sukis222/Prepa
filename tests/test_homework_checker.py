"""Homework checker and its Telegram tool with a scripted model; no network calls."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from prepa.agents.contracts import ImageInput
from prepa.agents.homework_checker import HomeworkChecker, feedback
from prepa.agents.homework_checker.agent import HomeworkCheck
from prepa.agents.runtime import AgentResponseError
from prepa.llm import LLMError
from prepa.schemas.tutoring import TaskCard, ToolRequest, Upload
from prepa.tutoring import telegram
from prepa.tutoring.homework import MANUAL, HomeworkTool, image_type

JPEG = b"\xff\xd8\xff\xe0 fake jpeg"
PNG = b"\x89PNG\r\n\x1a\n fake png"
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 "
TASKS = (
    TaskCard(id="ohm-1", statement="Найдите ток при $U=6$ В, $R=3$ Ом.", solution="$I=2$ А."),
    TaskCard(id="ohm-2", statement="Найдите мощность.", solution="$P=12$ Вт."),
)


def verdicts(*items, legibility="good"):
    return {
        "tasks": [
            {
                "task_id": task_id,
                "transcription": "I = U/R = 2 A",
                "student_answer": answer,
                "verdict": verdict,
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
    result = run(HomeworkChecker(model).check(TASKS, " I = 2 A ", [photo]))
    assert [t.task_id for t in result.tasks] == ["ohm-1", "ohm-2"]
    (call,) = model.calls
    payload = json.loads(call["user_prompt"])
    assert payload["typed_work"] == "I = 2 A" and payload["photos"] == 1
    assert payload["tasks"][0] == {
        "task_id": "ohm-1",
        "statement": TASKS[0].statement,
        "reference": "$I=2$ А.",
    }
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
    assert text.startswith("Проверка ДЗ: верно 1 из 2.")
    assert "фото чётче" in text and "Твой ответ: 2 А" in text
    assert "— P = UI: взят не тот ток Подставь I = 2 А." in text
    assert "Задача 2: частично верно." in text
    short = feedback(check, limit=40)
    assert len(short) == 40 and short.endswith("…")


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
    result = run(HomeworkTool(HomeworkChecker(model), fetch)(request(uploads=uploads)))
    assert not result.is_stub and result.text.startswith("Проверка ДЗ: верно 1 из 2.")
    assert result.text.endswith("Не проверено вложений: 3 (нужны фото JPG, PNG или WebP).")
    assert [i.media_type for i in model.calls[0]["images"]] == ["image/jpeg", "image/png"]
    assert fetch.await_count == 4  # the voice message is never downloaded


def test_tool_keeps_at_most_eight_images():
    fetch = AsyncMock(return_value=JPEG)
    model = Model(GOOD)
    uploads = tuple(Upload(kind="photo", file_id=str(i)) for i in range(10))
    result = run(HomeworkTool(HomeworkChecker(model), fetch)(request(uploads=uploads)))
    assert len(model.calls[0]["images"]) == 8 and "вложений: 2" in result.text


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
