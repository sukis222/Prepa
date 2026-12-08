"""Lesson-summary acceptance cases use synthetic dialogue and a scripted provider."""

import asyncio
import json

import pytest

from prepa.schemas.tutoring import ToolRequest, Upload
from prepa.tutoring.summary import TutorSummarizer

TEACHER = "Преподаватель: Сегодня разобрали закон Ома."
STUDENT = "Ученик: Я разделил напряжение на сопротивление."
QUOTE = "Я разделил напряжение на сопротивление."


def run(work, *, context="", llm=None, uploads=()):
    request = ToolRequest(request_id="job-47", work=work, student_context=context, uploads=uploads)
    return asyncio.run(TutorSummarizer(llm)(request))


def test_extracts_only_explicitly_covered_topics_and_preserves_old_context():
    result = run(
        "\n".join([TEACHER, STUDENT, "Учитель: Завтра разберём закон Архимеда."]),
        context="Ранее подтверждены силы трения.",
    )
    assert result.compact == "Ранее подтверждены силы трения.\nПройдено: закон Ома"
    assert f"«{QUOTE}»" in result.summary
    assert "закон Ома" in result.summary and "Архимед" not in result.summary
    assert not result.is_stub
    assert run(TEACHER + "\n" + STUDENT, context=result.compact).compact == result.compact


@pytest.mark.parametrize(
    "dialogue",
    [
        TEACHER,
        TEACHER + "\nStudent: Да, теперь всё понятно!",
        TEACHER + "\nStudent: Да, я понял!",
        TEACHER + "\nУченик: Я понял закон Ома.",
        TEACHER + "\nАнтон: Я делю напряжение на сопротивление.",
        TEACHER + "\nУченик: На следующем занятии разберём закон Ома.",
    ],
)
def test_no_pupil_evidence_does_not_change_context(dialogue):
    result = run(dialogue, context="Старая запись", llm=ForbiddenLLM())
    assert result.compact == "Старая запись"
    assert "Недостаточно данных" in result.summary


class ForbiddenLLM:
    async def generate(self, **kwargs):
        raise AssertionError("there is no attributed evidence")


@pytest.mark.parametrize(
    "content",
    [
        "\ufeffWEBVTT\n\nNOTE от редактора\nУченик: выдуманная фраза\n\n"
        "STYLE\nadd styling\n\ncue-id\n00:00:02.000 --> 00:00:04.000\n"
        "<v Анна>неизвестный спикер</v><v Ученица>Я разделила напряжение &amp; ток.</v>",
        "1\r\n00:00:02,000 --> 00:00:04,000\r\nStudent: <i>Я разделила напряжение &amp; ток.</i>",
    ],
)
def test_subtitles_roles_formatting_and_metadata(content):
    result = run(content)
    assert result.summary == "Ученик: «Я разделила напряжение & ток.»"


def test_continuation_of_named_srt_cue_stops_on_next_speaker_or_cue():
    result = run(
        "1\n00:00:01,000 --> 00:00:03,000\nУченик: Нахожу разность потенциалов.\n"
        "Потомок измеряет напряжение в вольтах.\nПавел: неустановленный говорящий\n"
        "Эта часть чужая.\n\n2\n00:00:03,001 --> 00:00:05,000\nНе указан новый говорящий."
    )
    assert "Потомок измеряет" in result.summary
    assert "чужая" not in result.summary and "неустановленный" not in result.summary


def test_refuses_unreadable_or_unsupported_uploads_before_calling_model():
    clip = Upload(kind="voice", file_id="sample")
    assert not run(STUDENT, uploads=(clip,), llm=ForbiddenLLM()).summary
    assert not run("WEBVTT\n\n00:00:01.000 --> 00:00:02.000", llm=ForbiddenLLM()).summary


def test_correction_explicit_retraction_and_future_sentence_are_not_covered():
    result = run(
        TEACHER + "\n" + STUDENT + "\nУчитель: Ошибка! Эту тему мы ещё не проходили.\n"
        "Учитель: Разобрали механику? Мы прошли не оптику. Разобрали силу, но это план."
    )
    assert not result.compact


def test_late_difficulty_and_final_self_correction_survive_long_input():
    difficulty = "я не понимаю связь заряда с током."
    text = " ".join(["обсудили"] * 300 + [difficulty])
    transcript = [f"Student: Я вычислил силу номер {i}." for i in range(10)]
    transcript.extend(
        [
            "Ученик: " + text,
            "Ученик: Я ошибся в предыдущем ответе. Сейчас сила равна пяти ньютонам.",
            "Ученик: На следующем уроке разберём скорость.",
        ]
    )
    result = run("\n".join(transcript))
    assert difficulty in result.summary and difficulty in result.compact
    assert "пяти ньютонам" in result.summary and "скорость" not in result.compact
    assert len(result.summary.split()) <= 200


def test_context_overflow_requires_manual_edit_and_keeps_old_context():
    old = "п" * 6000
    result = run(TEACHER + "\n" + STUDENT, context=old)
    assert result.compact == old and not result.summary
    assert QUOTE in result.text and "вручную" in result.text


class ScriptedLLM:
    def __init__(self, response):
        self.response = response
        self.candidates = []

    async def generate(self, *, system_prompt, user_prompt, response_schema):
        payload = json.loads(user_prompt)
        assert set(payload) == {"candidates"}
        self.candidates = payload["candidates"]
        assert all(set(c) == {"id", "quote"} for c in self.candidates)
        assert "предыдущий приватный контекст" not in user_prompt
        assert response_schema["title"] == "QuoteSelection"
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.mark.parametrize(
    "reply",
    [
        "не JSON",
        TimeoutError(),
        "x" * 4001,
        {},
        {"selected": [999]},
        {"selected": [1, 1]},
        {"selected": [True]},
        {"selected": ["1"]},
        {"selected": [0]},
        {"selected": [1, 2, 3, 4, 5]},
        {"selected": [1], "finding": "Освоен закон Архимеда."},
    ],
)
def test_invalid_quote_selection_preserves_offline_draft(reply):
    text = TEACHER + "\n" + STUDENT + "\nУченик: Но пока путаю величины."
    old = "предыдущий приватный контекст"
    online = run(text, context=old, llm=ScriptedLLM(reply))
    offline = run(text, context=old)
    assert online.summary == offline.summary and online.compact == offline.compact
    assert "Модель не вернула" in online.text


def test_model_abstention_keeps_administrative_quotes_and_teacher_claims_out_of_profile():
    llm = ScriptedLLM({"selected": []})
    old = "Пройдено: механика\nТрудности: единицы измерения"
    quotes = ["Я не могу включить микрофон.", "Переложил тетрадь на край стола."]
    result = run(TEACHER + "\n" + "\n".join("Ученик: " + q for q in quotes), context=old, llm=llm)
    assert [c["quote"] for c in llm.candidates] == quotes
    assert "Модель не нашла" in result.text and "Недостаточно данных" in result.summary
    assert all(quote not in result.summary for quote in quotes)
    assert "закон Ома" not in result.summary and result.compact == old


def test_takes_selected_ids_in_transcript_order_and_retains_late_correction():
    quotes = [
        QUOTE,
        "Я умножил показания вольтметра на два.",
        "Я записал значение тока в таблицу.",
        "Я подставил длину провода в формулу.",
        "Но я не понимаю переход к сопротивлению.",
    ]
    text = "Учитель: На следующем занятии разберём трение.\n" + "\n".join(
        "Ученик: " + q for q in quotes
    )
    llm = ScriptedLLM('{"selected": [3, 1]}')
    online = run(text, llm=llm)
    assert llm.candidates == [{"id": i, "quote": q} for i, q in enumerate(quotes, 1)]
    assert online.summary.splitlines() == [
        f"Ученик: «{q}»" for q in (quotes[0], quotes[2], quotes[4])
    ]
    assert "отобранным моделью" in online.text


def test_long_input_samples_bounded_candidates_from_whole_session():
    lines = [f"Ток равен {i} амперам." for i in range(100)]
    llm = ScriptedLLM({"selected": [1]})
    online = run("\n".join("Ученик: " + q for q in lines), llm=llm)
    assert len(llm.candidates) == 48
    assert llm.candidates[0]["quote"] == lines[0] and llm.candidates[-1]["quote"] == lines[-1]
    assert online.summary == f"Ученик: «{lines[0]}»"


@pytest.mark.parametrize(
    ("lesson", "expected"),
    [
        ("Разобрали закон Ома. Закон Архимеда не проходили.", "Пройдено: закон Ома"),
        ("Разобрали 3.9.1.", "Пройдено: 3.9.1"),
        ("Сегодня прошли 4.2.1. Разобрали 3.9.1.", "Пройдено: 4.2.1\nПройдено: 3.9.1"),
        ("Разобрали 3.9.1?", ""),
        ("Планировали пройти 3.9.1. Эту тему мы ещё не разбирали.", ""),
        ("Разобрали закон Ома. Нет, я ошибся, мы только собирались его пройти.", ""),
        ("Разобрали закон Ома. Разобрали механику. Закон Ома не проходили.", "Пройдено: механику"),
        ("Разобрали закон Ома. Закон Ома для полной цепи не проходили.", "Пройдено: закон Ома"),
    ],
)
def test_retraction_targets_only_a_named_topic_or_the_immediate_referent(lesson, expected):
    result = run("Учитель: " + lesson + "\n" + STUDENT)
    assert result.compact == expected and result.summary


def test_previously_confirmed_topic_can_only_be_retracted_in_teacher_edit():
    old = "Пройдено: механика; закон Ома"
    result = run("Учитель: Мы ещё не проходили закон Ома.\n" + STUDENT, context=old)
    assert result.compact == old and not result.summary
    assert "вручную" in result.text


def test_ambiguous_pronoun_across_turns_requests_edit_instead_of_guessing():
    result = run(TEACHER + "\n" + STUDENT + "\nУчитель: Мы его только собирались пройти.")
    assert not result.summary and "исправление темы" in result.text
