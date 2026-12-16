"""Classify a tutoring message using only the schema and prompt for its role."""

import json
from importlib.resources import files
from typing import Literal

from prepa.agents.contracts import StructuredLLM
from prepa.schemas.tutoring import StudentIntent, TeacherIntent


async def classify_intent(
    llm: StructuredLLM,
    role: Literal["student", "teacher"],
    text: str,
    *,
    missing: tuple[str, ...] = (),
) -> StudentIntent | TeacherIntent:
    schema = StudentIntent if role == "student" else TeacherIntent
    prompt = files(__package__).joinpath(f"{role}-intent.md").read_text(encoding="utf-8")
    payload: dict[str, object] = {"role": role, "text": text[:4000]}
    if role == "teacher" and missing:
        payload["pending_lesson_fields"] = missing
    raw = await llm.generate(
        system_prompt=prompt,
        user_prompt=json.dumps(payload, ensure_ascii=False),
        response_schema=schema.model_json_schema(),
    )
    return schema.model_validate_json(raw) if isinstance(raw, str) else schema.model_validate(raw)
