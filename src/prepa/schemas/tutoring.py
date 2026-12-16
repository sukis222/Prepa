"""Public contracts for the tutoring workflow; no transport or provider credentials."""

from typing import Annotated, Literal

from pydantic import Field

from prepa.schemas.content import Contract

Short = Annotated[str, Field(min_length=1, max_length=4000)]


class Upload(Contract):
    kind: Literal["photo", "document", "audio", "voice"]
    file_id: Annotated[str, Field(min_length=1, max_length=500)]
    name: str = ""


class TaskCard(Contract):
    id: str
    statement: str
    solution: str = ""


class PastHint(Contract):
    """A hint already given to the pupil for the same assignment."""

    task_id: Annotated[str, Field(min_length=1, max_length=100)]
    text: Annotated[str, Field(max_length=4000)]


class ToolRequest(Contract):
    request_id: str
    topic: str = ""
    topic_label: Annotated[str, Field(max_length=2000)] = ""
    exam_part: Literal[1, 2] | None = None
    varied: bool = False
    prefer_harder: bool = False
    lesson_count: Annotated[int, Field(ge=1, le=30)] = 10
    homework_count: Annotated[int, Field(ge=0, le=20)] = 5
    # Only tools that need it receive context. Lesson creation always receives "".
    student_context: Annotated[str, Field(max_length=6000)] = ""
    # Optional heading from the latest confirmed lesson, used only for assessments.
    recent_topics: Annotated[str, Field(max_length=6000)] = ""
    task_ids: tuple[str, ...] = ()
    tasks: tuple[TaskCard, ...] = ()
    work: Annotated[str, Field(max_length=100000)] = ""
    uploads: Annotated[tuple[Upload, ...], Field(max_length=10)] = ()
    # Hint requests only: earlier hints of this pupil for the same assignment, oldest first.
    previous_hints: Annotated[tuple[PastHint, ...], Field(max_length=100)] = ()


class StoredFile(Contract):
    name: str
    content_base64: str
    audience: Literal["student", "teacher"] = "student"
    section: Literal["lesson", "homework", "assessment", "context"] = "lesson"


class ToolResult(Contract):
    text: Short
    is_stub: bool = False
    files: tuple[StoredFile, ...] = ()
    lesson_ids: tuple[str, ...] = ()
    homework_ids: tuple[str, ...] = ()
    lesson_tasks: tuple[TaskCard, ...] = ()
    homework_tasks: tuple[TaskCard, ...] = ()
    summary: str = ""
    compact: Annotated[str, Field(max_length=6000)] = ""
    # Tasks the result is about; a hint names the one task it helped with.
    task_ids: tuple[str, ...] = ()


class TeacherIntent(Contract):
    action: Literal["lesson", "assessment", "summary", "help"]
    pupil: Annotated[str, Field(max_length=100)] = ""
    topics: Annotated[
        tuple[Annotated[str, Field(min_length=1, max_length=80)], ...], Field(max_length=8)
    ] = ()
    chapters: Annotated[
        tuple[Annotated[str, Field(pattern=r"^\d+$", max_length=4)], ...], Field(max_length=8)
    ] = ()
    exam_part: Literal[1, 2] | None = None
    varied: bool | None = None
    prefer_harder: bool | None = None
    lesson_count: Annotated[int, Field(ge=1, le=30)] | None = None
    homework_count: Annotated[int, Field(ge=0, le=20)] | None = None


class LessonTopicChoice(Contract):
    code: Annotated[str, Field(max_length=100)] | None


class StudentIntent(Contract):
    action: Literal["hint", "submit", "help", "unsupported"]
