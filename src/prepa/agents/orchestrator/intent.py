"""Classify a tutoring message using only the schema and prompt for its role."""

import json
from importlib.resources import files
from typing import Literal

from prepa.agents.contracts import StructuredLLM
from prepa.schemas.tutoring import LessonTopicChoice, StudentIntent, TeacherIntent


async def classify_intent(
    llm: StructuredLLM,
    role: Literal["student", "teacher"],
    text: str,
    *,
    missing: tuple[str, ...] = (),
    chapters: dict[str, str] | None = None,
) -> StudentIntent | TeacherIntent:
    schema = StudentIntent if role == "student" else TeacherIntent
    prompt = files(__package__).joinpath(f"{role}-intent.md").read_text(encoding="utf-8")
    payload: dict[str, object] = {"role": role, "text": text[:4000]}
    if role == "teacher" and missing:
        payload["pending_lesson_fields"] = missing
    if role == "teacher" and chapters:
        payload["catalog_chapters"] = chapters
    raw = await llm.generate(
        system_prompt=prompt,
        user_prompt=json.dumps(payload, ensure_ascii=False),
        response_schema=schema.model_json_schema(),
    )
    return schema.model_validate_json(raw) if isinstance(raw, str) else schema.model_validate(raw)


async def choose_lesson_topic(
    llm: StructuredLLM, topic: str, candidates: dict[str, str]
) -> str | None:
    prompt = files(__package__).joinpath("lesson-topic.md").read_text(encoding="utf-8")
    raw = await llm.generate(
        system_prompt=prompt,
        user_prompt=json.dumps({"topic": topic, "catalog_topics": candidates}, ensure_ascii=False),
        response_schema=LessonTopicChoice.model_json_schema(),
    )
    choice = (
        LessonTopicChoice.model_validate_json(raw)
        if isinstance(raw, str)
        else LessonTopicChoice.model_validate(raw)
    )
    return choice.code if choice.code in candidates else None
