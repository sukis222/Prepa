"""Resolve lesson phrases to entries from the local bank before confirmation."""

import asyncio
from dataclasses import dataclass, field

from prepa.agents.contracts import StructuredLLM
from prepa.agents.orchestrator.intent import choose_lesson_topic
from prepa.llm import LLMError
from prepa.tutoring.catalog import EXAM_PART_TITLES, exam_topic_number, full_exam_part
from prepa.tutoring.topics import TopicMenu, match_lesson_options


@dataclass(frozen=True)
class LessonTopicResolution:
    matched: dict[str, str] = field(default_factory=dict)
    unresolved: tuple[str, ...] = ()
    suggestions: dict[str, str] = field(default_factory=dict)


async def resolve_lesson_topics(
    menu: TopicMenu,
    topics: tuple[str, ...],
    chapters: tuple[str, ...],
    exam_part: int | None,
    llm: StructuredLLM | None,
) -> LessonTopicResolution:
    available_chapters = menu.lesson_chapters()
    chapters = tuple(code for code in dict.fromkeys(chapters) if code in available_chapters)
    options = menu.lesson_options(chapters, exam_part)
    all_options = menu.lesson_options((), exam_part) if chapters else options
    exam_options = menu.lesson_exam_options(exam_part)

    async def resolve(topic: str) -> tuple[str | None, dict[str, str]]:
        if (part := full_exam_part(topic)) is not None:
            title = EXAM_PART_TITLES[part]
            if menu.has_full_exam(part):
                return title, {title: title}
            return None, {}
        if (number := exam_topic_number(topic)) is not None:
            code = f"ЕГЭ {number}"
            return (code, exam_options) if code in exam_options else (None, {})
        if topic in all_options:
            return topic, all_options
        exact = match_lesson_options(topic, options)
        if len(exact) == 1:
            return exact[0], options
        if exact:
            return None, {code: options[code] for code in exact}
        if llm and chapters and options:
            try:
                chosen = await choose_lesson_topic(llm, topic, options)
            except (ValueError, TimeoutError, LLMError):
                return None, {}
            return chosen, options if chosen else {}
        return None, {}

    results = await asyncio.gather(*(resolve(topic) for topic in topics))
    matched = {}
    unresolved = []
    suggestions: dict[str, str] = {}
    for topic, (code, choices) in zip(topics, results, strict=True):
        if code is None:
            unresolved.append(topic)
            suggestions = choices
        else:
            matched[code] = choices[code]
    return LessonTopicResolution(
        matched, tuple(unresolved), suggestions if len(unresolved) == 1 else {}
    )
