"""Track actual mastered topics across homework and distinct assessments."""

import base64

from prepa.agents.orchestrator.router import AgentAction
from prepa.schemas.tutoring import ToolRequest, ToolResult
from prepa.tutoring.orchestrator import context_files
from prepa.tutoring.progress import COMPLETED, PARTIALLY_COMPLETED, topic_progress
from prepa.tutoring.state import Job, Pupil, Workspace


def test_context_files_keep_lesson_order_and_list_unstudied_topics():
    pupil = Pupil(
        id="anna",
        name="Анна",
        username="-",
        journal=["Занятие 1\nТемы занятия: Оптика", "Занятие 2\nТемы занятия: Термодинамика"],
    )
    compact, statuses = context_files(
        pupil, {"4.1": "Оптика", "2.11": "Термодинамика"}, {"4.1": PARTIALLY_COMPLETED}
    )
    assert compact.name == "Краткий контекст.md" and statuses.name == "Статусы тем.md"
    text = base64.b64decode(compact.content_base64).decode()
    assert text.index("Оптика") < text.index("Термодинамика")
    text = base64.b64decode(statuses.content_base64).decode()
    assert "Оптика — **Частично пройдено**" in text
    assert "Термодинамика — **Не пройдено**" in text


def assignment(identifier, *, pupil="anna", assessment=True, tasks=("a", "b", "c")):
    return Job(
        id=identifier,
        action=AgentAction.BUILD_ASSESSMENT if assessment else AgentAction.BUILD_LESSON,
        request=ToolRequest(request_id=identifier),
        actor_id=1,
        published_to=pupil,
        status="ready",
        result=ToolResult(
            text="Выдано",
            lesson_ids=tasks if assessment else (),
            homework_ids=tasks if not assessment else (),
        ),
    )


def attempt(identifier, parent, created, *, pupil="anna", solved=(), decision="approved"):
    return Job(
        id=identifier,
        action=AgentAction.CHECK_HOMEWORK,
        request=ToolRequest(request_id=identifier),
        actor_id=10,
        student_id=pupil,
        parent_id=parent.id,
        created_at=created,
        status="ready",
        decision=decision,
        result=ToolResult(text="Отзыв", task_ids=solved),
    )


def test_progress_uses_only_confirmed_evidence_and_distinct_assessments():
    practice = assignment("homework", assessment=False, tasks=("a", "c"))
    first = assignment("exam-1")
    second = assignment("exam-2")
    other_pupil = assignment("exam-3", pupil="boris")
    jobs = [
        attempt("second-attempt", second, 6, solved=("a", "b", "unknown")),
        attempt("redo", first, 4, decision="all_correct"),
        attempt("first-attempt", first, 3, solved=("a", "b", "c")),
        attempt("practice", practice, 2, solved=("c", "a", "unknown")),
        attempt("returned", second, 5, decision="revise", solved=("a", "b", "c")),
        attempt("forged-parent", other_pupil, 1, solved=("a", "b", "c")),
        practice,
        first,
        second,
        other_pupil,
    ]
    state = Workspace(jobs={job.id: job for job in jobs})
    topics = {"a": ("1.1",), "b": ("1.1",), "c": ("2.1",), "unknown": ("3.1",)}

    assert list(topic_progress(state, "anna", topics).items()) == [
        ("1.1", COMPLETED),
        ("2.1", PARTIALLY_COMPLETED),
    ]
    assert topic_progress(state, "boris", topics) == {}
    del state.jobs["second-attempt"]
    assert topic_progress(state, "anna", topics) == {
        "1.1": PARTIALLY_COMPLETED,
        "2.1": PARTIALLY_COMPLETED,
    }


def test_assessment_requires_all_tasks_on_topic_to_be_correct():
    first = assignment("exam-1")
    second = assignment("exam-2")
    confirmed = attempt("first", first, 1, decision="all_correct")
    partial = attempt("partial", second, 2, solved=("a", "c"))
    jobs = (first, second, confirmed, partial)
    state = Workspace(jobs={job.id: job for job in jobs})
    assert topic_progress(state, "anna", {"a": ("1.1",), "b": ("1.1",), "c": ("2.1",)}) == {
        "2.1": COMPLETED
    }
