"""Reconstruct topic progress from teacher-confirmed assignment attempts."""

from collections.abc import Mapping

from prepa.agents.orchestrator.router import AgentAction
from prepa.tutoring.state import Workspace

NOT_COMPLETED = "Не пройдено"
PARTIALLY_COMPLETED = "Частично пройдено"
COMPLETED = "Пройдено"


def topic_progress(
    state: Workspace, pupil_id: str, task_topics: Mapping[str, tuple[str, ...]]
) -> dict[str, str]:
    """Return achieved statuses in the order of the first qualifying work on each topic."""
    assessments: dict[str, set[str]] = {}
    progress: dict[str, str] = {}
    for attempt in sorted(state.jobs.values(), key=lambda job: job.created_at):
        if (
            attempt.action != AgentAction.CHECK_HOMEWORK
            or attempt.student_id != pupil_id
            or attempt.decision not in ("approved", "all_correct")
            or not attempt.result
        ):
            continue
        parent = state.jobs.get(attempt.parent_id)
        if parent is None or parent.published_to != pupil_id or not parent.result:
            continue
        assessment = parent.action == AgentAction.BUILD_ASSESSMENT
        if assessment:
            assigned = set(parent.result.lesson_ids) | {
                task.id for task in parent.result.lesson_tasks
            }
        elif parent.action == AgentAction.BUILD_LESSON:
            assigned = set(parent.result.homework_ids) | {
                task.id for task in parent.result.homework_tasks
            }
        else:
            continue
        correct = assigned if attempt.decision == "all_correct" else set(attempt.result.task_ids)
        tasks_by_topic: dict[str, set[str]] = {}
        for task_id in sorted(assigned):
            for topic in task_topics.get(task_id, ()):
                tasks_by_topic.setdefault(topic, set()).add(task_id)
        for topic, ids in tasks_by_topic.items():
            if assessment:
                if ids <= correct:
                    accepted = assessments.setdefault(topic, set())
                    accepted.add(parent.id)
                    if len(accepted) >= 2:
                        progress[topic] = COMPLETED
            elif ids & correct:
                progress.setdefault(topic, PARTIALLY_COMPLETED)
    return progress
