"""Internal persisted aggregates. Public agent contracts live in schemas/tutoring.py."""

from time import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from prepa.schemas.tutoring import StoredFile, ToolRequest, ToolResult, Upload


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Pupil(Record):
    id: str
    name: str
    username: str
    user_id: int | None = None
    pending_user_id: int | None = None
    pending_username: str = ""
    journal: list[str] = Field(default_factory=list)
    compact: str = ""


class Session(Record):
    step: str
    values: dict[str, str] = Field(default_factory=dict)


class Job(Record):
    id: str
    created_at: float = Field(default_factory=time)
    action: str
    request: ToolRequest
    actor_id: int
    student_id: str = ""
    parent_id: str = ""
    status: Literal["queued", "running", "ready", "failed"] = "queued"
    token: str = ""
    lease_until: float = 0
    attempts: int = 0
    result: ToolResult | None = None
    error: str = ""
    approved: bool = False
    published_to: str = ""
    delivered_to_student: bool = False
    delivered_at: float = 0
    decision: str = ""
    teacher_verdict: str = ""
    context_revision: int = 0


class Notice(Record):
    id: str
    created_at: float = Field(default_factory=time)
    recipient: int
    text: str
    files: tuple[StoredFile, ...] = ()
    uploads: tuple[Upload, ...] = ()
    buttons: tuple[tuple[str, str], ...] = ()
    delivery_job_id: str = ""
    transient: bool = False
    attempts: int = 0
    next_attempt: float = 0


class Workspace(Record):
    # Set when the teacher joined with the demo access code instead of the allowlist.
    granted_by_code: bool = False
    students: dict[str, Pupil] = Field(default_factory=dict)
    sessions: dict[str, Session] = Field(default_factory=dict)
    jobs: dict[str, Job] = Field(default_factory=dict)
    outbox: dict[str, Notice] = Field(default_factory=dict)
    processed: list[str] = Field(default_factory=list)
    transient_messages: dict[int, list[int]] = Field(default_factory=dict)
    consumed_messages: dict[int, list[int]] = Field(default_factory=dict)
