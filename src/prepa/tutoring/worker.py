"""Durable tool jobs and an at-least-once notification outbox."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from uuid import uuid4

from prepa.agents.orchestrator.router import AgentAction, AgentRouter
from prepa.schemas.tutoring import ToolRequest, ToolResult
from prepa.tutoring.orchestrator import job_label, notice
from prepa.tutoring.repository import Repository
from prepa.tutoring.state import Job, Notice, Workspace

logger = logging.getLogger(__name__)


def _notify_failure(state: Workspace, teacher: int, job: Job) -> None:
    notice(
        state,
        teacher,
        f"{job_label(state, job)}. {job.error}",
        buttons=(("Повторить обработку", "/retry " + job.id),),
    )
    if job.actor_id != teacher and job.action in (
        AgentAction.CHECK_HOMEWORK,
        AgentAction.GIVE_HINT,
    ):
        notice(
            state,
            job.actor_id,
            "Не удалось обработать запрос. Преподаватель может повторить обработку.",
        )


class Worker:
    def __init__(
        self,
        repository: Repository,
        router: AgentRouter[ToolRequest, ToolResult],
        deliver: Callable[[Notice], Awaitable[tuple[int, ...] | None]],
        teacher_ids: frozenset[int] | None = None,
        *,
        delete_message: Callable[[int, int], Awaitable[None]] | None = None,
        edit_notice: Callable[[Notice, int], Awaitable[bool]] | None = None,
    ):
        self.repository, self.router, self.deliver = repository, router, deliver
        self.teacher_ids = teacher_ids
        self.delete_message = delete_message
        self.edit_notice = edit_notice

    async def process(self, teacher: int) -> bool:
        if self.teacher_ids is not None and teacher not in self.teacher_ids:
            return False
        claimed: Job | None = None
        async with self.repository.transaction(teacher) as unit:
            for job in sorted(unit.state.jobs.values(), key=lambda item: item.created_at):
                if job.status == "running" and job.lease_until < time.time() and job.attempts >= 3:
                    job.status, job.error = "failed", "Обработка прервана."
                    _notify_failure(unit.state, teacher, job)
                if job.status == "queued" or (
                    job.status == "running" and job.lease_until < time.time()
                ):
                    job.status, job.token = "running", uuid4().hex
                    job.lease_until, job.attempts = time.time() + 600, job.attempts + 1
                    claimed = Job.model_validate(job.model_dump())
                    break
        if claimed is None:
            return False
        result, error = None, ""
        try:
            async with asyncio.timeout(540):
                raw = await self.router.dispatch(AgentAction(claimed.action), claimed.request)
                result = ToolResult.model_validate(raw.model_dump())
        except ValueError as exc:
            # Local lesson errors are safe fixed diagnostics; provider errors are never echoed.
            error = (
                str(exc).replace("/topics", "меню «Темы»")[:500]
                if claimed.action == AgentAction.BUILD_LESSON
                else "Некорректный результат инструмента."
            )
        except Exception:
            logger.exception("Tutoring tool failed: %s", claimed.action, exc_info=False)
            error = "Не удалось завершить обработку."
        async with self.repository.transaction(teacher) as unit:
            job = unit.state.jobs[claimed.id]
            if job.status != "running" or job.token != claimed.token:
                return True
            job.status, job.result, job.error = "ready" if result else "failed", result, error
            if result is None:
                _notify_failure(unit.state, teacher, job)
                return True
            if job.action == AgentAction.CHECK_HOMEWORK:
                notice(
                    unit.state,
                    teacher,
                    f"{job_label(unit.state, job)}\n"
                    + job.request.work[:12000]
                    + "\n\n"
                    + result.text,
                    uploads=job.request.uploads,
                    buttons=(
                        ("Одобрить", "/approve " + job.id),
                        ("Всё решено верно", "/all_correct " + job.id),
                        ("На доработку", "/revise " + job.id),
                        ("Исправить", "/correct " + job.id),
                        ("Отклонить и проверить самому", "/reject " + job.id),
                    ),
                )
            elif job.action == AgentAction.GIVE_HINT:
                notice(
                    unit.state,
                    job.actor_id,
                    result.text.replace(
                        "через /submit: преподаватель", "кнопкой «Сдать работу». Преподаватель"
                    ),
                    buttons=(
                        ("Спросить о задаче", "/hint " + job.parent_id),
                        ("Сдать работу", "/submit " + job.parent_id),
                    )
                    if job.parent_id
                    else (),
                )
            elif job.action == AgentAction.SUMMARIZE_LESSON:
                notice(
                    unit.state,
                    teacher,
                    f"{job_label(unit.state, job)}\n"
                    + result.text
                    + (
                        "\n\nИтог:\n" + result.summary + "\n\nКраткий контекст:\n" + result.compact
                        if result.summary
                        else ""
                    ),
                    buttons=(("Ввести итог и контекст", "/summary_text " + job.id),)
                    if result.is_stub or not result.summary
                    else (
                        ("Подтвердить итог", "/confirm_summary " + job.id),
                        ("Исправить", "/summary_text " + job.id),
                    ),
                )
            elif job.action == AgentAction.BUILD_ASSESSMENT and not result.files:
                notice(
                    unit.state,
                    teacher,
                    f"{job_label(unit.state, job)}\n"
                    + result.text.replace("/topics", "меню «Темы»"),
                )
            else:
                notice(
                    unit.state,
                    teacher,
                    f"{job_label(unit.state, job)}\n{result.text}",
                    files=result.files,
                    buttons=(
                        ("Отправить ученику", "/choose " + job.id),
                        ("Открыть материалы", "/result " + job.id),
                    )
                    if not result.is_stub and any(f.audience == "student" for f in result.files)
                    else (),
                )
        return True

    async def flush(self, teacher: int) -> bool:
        if self.teacher_ids is not None and teacher not in self.teacher_ids:
            return False
        outgoing: Notice | None = None
        previous_id: int | None = None
        async with self.repository.transaction(teacher) as unit:
            for message in sorted(unit.state.outbox.values(), key=lambda item: item.created_at):
                if message.next_attempt <= time.time():
                    message.next_attempt = time.time() + 300
                    message.attempts += 1
                    outgoing = Notice.model_validate(message.model_dump())
                    previous = unit.state.transient_messages.get(outgoing.recipient, [])
                    if outgoing.transient and not (outgoing.files or outgoing.uploads) and previous:
                        previous_id = previous[-1]
                    break
        if outgoing is None:
            return False
        try:
            edited = (
                previous_id is not None
                and self.edit_notice is not None
                and await self.edit_notice(outgoing, previous_id)
            )
            sent_ids = (
                (previous_id,)
                if edited and previous_id is not None
                else await self.deliver(outgoing)
            )
        except Exception:
            # Do not log external exceptions containing user data or secrets.
            logger.warning("Telegram delivery failed; notice retained")
            async with self.repository.transaction(teacher) as unit:
                if outgoing.id in unit.state.outbox:
                    unit.state.outbox[outgoing.id].next_attempt = time.time() + min(
                        3600, 2 ** min(outgoing.attempts, 11)
                    )
        else:
            obsolete: list[int] = []
            async with self.repository.transaction(teacher) as unit:
                state = unit.state
                delivered = state.outbox.pop(outgoing.id, None)
                recipient = outgoing.recipient
                if delivered and (self.delete_message or self.edit_notice):
                    if self.delete_message:
                        obsolete = state.consumed_messages.pop(recipient, [])
                    # Durable results can arrive while a different dialog still needs its prompt.
                    if delivered.transient or str(recipient) not in state.sessions:
                        previous = state.transient_messages.pop(recipient, [])
                        if self.delete_message and self.edit_notice is None:
                            obsolete += previous
                    if (
                        delivered.transient
                        and not (delivered.files or delivered.uploads)
                        and sent_ids
                    ):
                        state.transient_messages[recipient] = list(sent_ids)
                job = state.jobs.get(delivered.delivery_job_id) if delivered else None
                pupil = state.students.get(job.published_to) if job else None
                if job and pupil:
                    job.delivered_to_student = True
                    job.delivered_at = time.time()
                    notice(
                        state,
                        teacher,
                        f"Материалы отправлены ученику «{pupil.name}».",
                        buttons=(("Открыть материалы", "/result " + job.id),),
                        transient=True,
                    )
            if self.delete_message:
                for message_id in obsolete:
                    await self.delete_message(outgoing.recipient, message_id)
        return True

    async def run_jobs(self) -> None:
        while True:
            try:
                for teacher in await self.repository.owners():
                    await self.process(teacher)
            except Exception:
                logger.warning("Tutoring queue unavailable; retrying")
            await asyncio.sleep(2)

    async def run_outbox(self) -> None:
        while True:
            busy = False
            try:
                for teacher in await self.repository.owners():
                    busy = await self.flush(teacher) or busy
            except Exception:
                logger.warning("Tutoring outbox unavailable; retrying")
            await asyncio.sleep(0.1 if busy else 2)
