"""One orchestrator owns roles, confirmations and dispatch; tools cannot change access."""

import base64
import json
import re
import secrets
from datetime import UTC, datetime
from uuid import uuid4

from prepa.agents.contracts import StructuredLLM
from prepa.agents.orchestrator.intent import classify_intent
from prepa.agents.orchestrator.router import AgentAction
from prepa.llm import LLMError
from prepa.schemas.tutoring import (
    PastHint,
    StoredFile,
    TaskCard,
    ToolRequest,
    Upload,
)
from prepa.tutoring.assessment import last_lesson_topics, overlaps_issued
from prepa.tutoring.repository import Repository, Unit
from prepa.tutoring.state import Job, Notice, Pupil, Session, Workspace
from prepa.tutoring.summary import has_transcript_roles, is_transcript_attachment
from prepa.tutoring.topics import TopicMenu

TEACHER_HELP = "Меню преподавателя. Выберите, что хотите сделать."
STUDENT_HELP = "Меню ученика. Здесь можно открыть материалы, сдать работу или попросить подсказку."
STUDENT_UNSUPPORTED = (
    "Не получилось понять, чем помочь. Если нужна подсказка, напиши номер задачи "
    "и расскажи, где застрял. Сдать работу или выбрать другое действие можно кнопками ниже."
)
TEACHER_MENU = (
    ("Составить занятие", "/lesson"),
    ("Проверочная", "/assessment"),
    ("Итог занятия", "/summary"),
    ("Отправить расшифровку", "/transcript"),
    ("Мои ученики", "/students"),
    ("Добавить ученика", "/student"),
    ("Контекст ученика", "/context"),
    ("История запросов", "/history"),
    ("Темы", "/topics"),
)
STUDENT_MENU = (
    ("Мои материалы", "/assignments"),
    ("Сдать работу", "/submit"),
    ("Попросить подсказку", "/hint"),
)
JOB_STATUS = {
    "queued": "в очереди",
    "running": "в работе",
    "ready": "готово",
    "failed": "не удалось завершить",
}
JOB_LABELS: dict[str, str] = {
    AgentAction.BUILD_LESSON: "Занятие",
    AgentAction.BUILD_ASSESSMENT: "Проверочная",
    AgentAction.CHECK_HOMEWORK: "Проверка работы",
    AgentAction.GIVE_HINT: "Подсказка",
    AgentAction.SUMMARIZE_LESSON: "Итог занятия",
}


def job_label(state: Workspace, job: Job) -> str:
    label = JOB_LABELS.get(job.action, "Запрос")
    pupil = state.students.get(job.student_id)
    if job.request.topic:
        label += f" «{job.request.topic}»"
    if pupil:
        label += f" ({pupil.name})"
    return label


def assignment_buttons(job: Job) -> tuple[tuple[str, str], ...]:
    return (
        ("Сдать работу", f"/submit {job.id}"),
        ("Попросить подсказку", f"/hint {job.id}"),
    )


def new_id() -> str:
    return uuid4().hex[:16]


def notice(
    state: Workspace,
    user_id: int,
    text: str,
    *,
    files: tuple[StoredFile, ...] = (),
    uploads: tuple[Upload, ...] = (),
    buttons: tuple[tuple[str, str], ...] = (),
    delivery_job_id: str = "",
) -> None:
    navigation = ("Отмена", "/cancel") if str(user_id) in state.sessions else ("Меню", "/help")
    shows_menu = navigation[1] == "/help" and buttons in (TEACHER_MENU, STUDENT_MENU)
    if not shows_menu and not any(command == navigation[1] for _, command in buttons):
        buttons += (navigation,)
    item = Notice(
        id=new_id(),
        recipient=user_id,
        text=text,
        files=files,
        uploads=uploads,
        buttons=buttons,
        delivery_job_id=delivery_job_id,
    )
    state.outbox[item.id] = item


def enqueue(
    state: Workspace,
    actor: int,
    action: AgentAction,
    *,
    student_id: str = "",
    parent_id: str = "",
    **values: object,
) -> Job:
    identifier = new_id()
    request = ToolRequest.model_validate({"request_id": identifier, **values})
    job = Job(
        id=identifier,
        actor_id=actor,
        action=action.value,
        request=request,
        student_id=student_id,
        parent_id=parent_id,
    )
    if student_id:
        job.context_revision = len(state.students[student_id].journal)
    state.jobs[identifier] = job
    return job


HINT_WINDOW = 24 * 60 * 60


def hints_today(state: Workspace, pupil_id: str) -> int:
    """Hint requests of the pupil in the last 24 hours, failed ones included."""
    since = datetime.now(UTC).timestamp() - HINT_WINDOW
    return sum(
        job.action == AgentAction.GIVE_HINT
        and job.student_id == pupil_id
        and job.created_at >= since
        for job in state.jobs.values()
    )


def past_hints(state: Workspace, pupil_id: str, parent_id: str) -> tuple[PastHint, ...]:
    """Real hints already given for this assignment, oldest first; stubs carry no task."""
    jobs = sorted(state.jobs.values(), key=lambda job: job.created_at)
    return tuple(
        PastHint(task_id=job.result.task_ids[0], text=job.result.text)
        for job in jobs
        if job.action == AgentAction.GIVE_HINT
        and job.student_id == pupil_id
        and job.parent_id == parent_id
        and job.result is not None
        and not job.result.is_stub
        and job.result.task_ids
    )[-100:]


def issued_tasks(state: Workspace, pupil_id: str) -> tuple[set[str], tuple[TaskCard, ...]]:
    ids: set[str] = set()
    cards: list[TaskCard] = []
    for job in state.jobs.values():
        if job.published_to == pupil_id and job.result:
            ids.update(job.result.lesson_ids + job.result.homework_ids)
            cards.extend(job.result.lesson_tasks + job.result.homework_tasks)
    return ids, tuple(cards)


def context_files(pupil: Pupil) -> tuple[StoredFile, ...]:
    return tuple(
        StoredFile(
            name=name,
            content_base64=base64.b64encode(text.encode()).decode(),
            audience="teacher",
            section="context",
        )
        for name, text in (
            (
                "Журнал занятий.md",
                "\n\n".join(pupil.journal) or "Подтверждённых занятий пока нет.",
            ),
            (
                "Краткий контекст.md",
                pupil.compact or "Подтверждённого краткого контекста пока нет.",
            ),
        )
    )


class Orchestrator:
    def __init__(
        self,
        repository: Repository,
        teacher_ids: frozenset[int] | None,
        bot_username: str,
        topics: TopicMenu | str,
        llm: StructuredLLM | None = None,
        hint_limit: int = 10,
    ):
        self.repository, self.teacher_ids = repository, teacher_ids
        self.bot_username, self.topics, self.llm = bot_username, topics, llm
        self.hint_limit = hint_limit

    def teacher_allowed(self, user_id: int) -> bool:
        return self.teacher_ids is None or user_id in self.teacher_ids

    async def handle(
        self,
        user_id: int,
        text: str,
        *,
        event_id: str,
        username: str = "",
        uploads: tuple[Upload, ...] = (),
    ) -> str | None:
        """Return only pre-auth responses; authenticated replies use the durable outbox."""
        if len(text) > 100000:
            return "Текст слишком длинный: максимум 100000 символов."
        binding = await self.repository.resolve(user_id)
        if text.startswith("/start join_"):
            token = text.removeprefix("/start join_")
            invitation = await self.repository.invitation(token)
            if invitation is None or binding is not None:
                return "Приглашение недоступно или аккаунт уже привязан."
            teacher_id, student_id = invitation
            if not self.teacher_allowed(teacher_id):
                return "Приглашение недоступно."
            if user_id == teacher_id:
                return "Нельзя привязать преподавателя как собственного ученика."
            async with self.repository.transaction(teacher_id) as unit:
                pupil = unit.state.students.get(student_id)
                if pupil is None or pupil.user_id is not None:
                    return "Приглашение недоступно."
                if pupil.pending_user_id not in (None, user_id):
                    return "Приглашение уже ожидает подтверждения преподавателем."
                pupil.pending_user_id = user_id
                pupil.pending_username = username
                notice(
                    unit.state,
                    teacher_id,
                    f"Привязка {pupil.name}: @{username or 'без_username'}. "
                    f"Ожидался @{pupil.username}. Подтвердите личность ученика.",
                    buttons=(
                        ("Подтвердить ученика", f"/bind {student_id} {user_id}"),
                        ("Отклонить", f"/unbind_pending {student_id} {user_id}"),
                    ),
                )
            return (
                "Заявка отправлена преподавателю. После подтверждения здесь появится приветствие."
            )
        teacher_id, student_id = binding if binding else (user_id, "")
        if not student_id and not self.teacher_allowed(user_id):
            return "Для входа ученика откройте приглашение преподавателя."
        student_unsupported = False
        # Free-text intent recognition is optional. The model cannot execute a tool or set identity.
        if self.llm and text and not text.startswith("/") and not uploads:
            async with self.repository.transaction(teacher_id) as unit:
                idle = str(user_id) not in unit.state.sessions
            if idle and (student_id or not has_transcript_roles(text)):
                try:
                    intent = await classify_intent(
                        self.llm, "student" if student_id else "teacher", text
                    )
                    if intent.action == "unsupported":
                        student_unsupported = True
                    else:
                        text = "/" + intent.action
                except (ValueError, TimeoutError, LLMError):
                    # Preserve the event and give the actor buttons even if the model fails.
                    text = "/help"
        async with self.repository.transaction(teacher_id) as unit:
            state = unit.state
            if event_id in state.processed:
                return None
            snapshot = Workspace.model_validate(state.model_dump())
            try:
                if student_unsupported:
                    notice(state, user_id, STUDENT_UNSUPPORTED, buttons=STUDENT_MENU)
                else:
                    await self._respond(unit, teacher_id, user_id, student_id, text, uploads)
            except (ValueError, KeyError):
                state.students, state.sessions = snapshot.students, snapshot.sessions
                state.jobs, state.outbox = snapshot.jobs, snapshot.outbox
                notice(
                    state,
                    user_id,
                    "Действие недоступно или ввод некорректен. Выберите, как продолжить.",
                )
            state.processed.append(event_id)
            state.processed = state.processed[-2000:]
        return None

    async def _respond(
        self,
        unit: Unit,
        teacher: int,
        user: int,
        pupil_id: str,
        text: str,
        uploads: tuple[Upload, ...],
    ) -> None:
        state = unit.state
        parts = text.split()
        command = parts[0].split("@")[0].lower() if parts else ""
        args = parts[1:]
        teacher_role = not pupil_id
        session = state.sessions.get(str(user))
        if command == "/cancel":
            state.sessions.pop(str(user), None)
            notice(state, user, "Ввод отменён. Уже подтверждённые задания продолжают выполняться.")
            return
        if command in ("/start", "/help", "/teacher"):
            notice(
                state,
                user,
                TEACHER_HELP if teacher_role else STUDENT_HELP,
                buttons=TEACHER_MENU if teacher_role else STUDENT_MENU,
            )
            return
        if command == "/skip_username" and session and session.step == "student_username":
            await self._input(unit, teacher, user, session, "-", ())
            return
        if session and (not command.startswith("/") or command in ("/confirm", "/done")):
            await self._input(unit, teacher, user, session, text, uploads)
            return
        if teacher_role:
            if session is None and (
                is_transcript_attachment(uploads) or (not uploads and has_transcript_roles(text))
            ):
                self._stage_transcript(state, teacher, text, uploads)
                return
            await self._teacher(unit, teacher, command, args)
        else:
            self._student(state, user, pupil_id, command, args)

    async def _teacher(self, unit: Unit, teacher: int, command: str, args: list[str]) -> None:
        state = unit.state
        if command in ("/student", "/add_student"):
            state.sessions[str(teacher)] = Session(step="student_name")
            notice(state, teacher, "Как зовут ученика?")
        elif command == "/transcript" and not args:
            if str(teacher) in state.sessions:
                raise ValueError("dialog already active")
            state.sessions[str(teacher)] = Session(step="summary_upload")
            notice(
                state,
                teacher,
                "Пришлите расшифровку текстом или одним файлом TXT, SRT или VTT. "
                "Затем выберите ученика.",
            )
        elif command == "/transcript_for" and len(args) == 2:
            session = state.sessions.get(str(teacher))
            if (
                session is None
                or session.step != "summary_pick"
                or session.values["token"] != args[0]
            ):
                raise ValueError("stale transcript selection")
            pupil = state.students[args[1]]
            upload = session.values.get("upload")
            self._queue_summary(
                state,
                teacher,
                pupil,
                session.values["work"],
                (Upload.model_validate_json(upload),) if upload else (),
            )
        elif command in ("/assessment", "/summary", "/context") and not args:
            notice(
                state,
                teacher,
                "Выберите ученика." if state.students else "Сначала добавьте ученика.",
                buttons=tuple((p.name, command + " " + p.id) for p in state.students.values())
                or (("Добавить ученика", "/student"),),
            )
        elif command == "/choose" and len(args) == 1:
            job = state.jobs[args[0]]
            if (
                job.status != "ready"
                or not job.result
                or not any(f.audience == "student" for f in job.result.files)
                or job.result.is_stub
            ):
                raise ValueError("not ready")
            recipients = tuple(
                (p.name, f"/send {job.id} {p.id}")
                for p in state.students.values()
                if p.user_id and (not job.student_id or job.student_id == p.id)
            )
            notice(
                state,
                teacher,
                "Кому выдать материалы?" if recipients else "Подходящих подключённых учеников нет.",
                buttons=recipients or (("Мои ученики", "/students"),),
            )
        elif command == "/students":
            notice(
                state,
                teacher,
                "\n".join(
                    p.name
                    + (f" (@{p.username})" if p.username != "-" else "")
                    + " — "
                    + ("подключён" if p.user_id else "не подключён")
                    for p in state.students.values()
                )
                or "Учеников пока нет.",
                buttons=tuple(
                    (f"Пригласить: {p.name}", f"/invite {p.id}")
                    for p in state.students.values()
                    if not p.user_id
                )
                + (("Добавить ученика", "/student"),),
            )
        elif command in ("/bind", "/unbind_pending") and len(args) == 2:
            pupil = state.students[args[0]]
            claimant = int(args[1])
            if pupil.pending_user_id != claimant:
                raise ValueError("stale binding")
            if command == "/bind":
                if not await unit.bind(claimant, pupil.id):
                    raise ValueError("already bound")
                pupil.user_id = claimant
                notice(state, claimant, STUDENT_HELP, buttons=STUDENT_MENU)
            pupil.pending_user_id = None
            notice(
                state,
                teacher,
                f"Аккаунт ученика «{pupil.name}» подключён."
                if command == "/bind"
                else f"Заявка ученика «{pupil.name}» отклонена.",
                buttons=(("Мои ученики", "/students"),)
                if command == "/bind"
                else (("Новое приглашение", f"/invite {pupil.id}"),),
            )
            if command != "/bind":
                await unit.invite(secrets.token_urlsafe(24), pupil.id)  # revoke the old link
        elif command == "/invite" and len(args) == 1:
            pupil = state.students[args[0]]
            if pupil.user_id:
                raise ValueError("bound")
            pupil.pending_user_id = None
            await self._invite(unit, teacher, pupil)
        elif command == "/topics":
            if isinstance(self.topics, str):
                notice(state, teacher, self.topics)
            else:
                if len(args) > 2:
                    raise ValueError("invalid catalog page")
                text, buttons = self.topics.view(
                    args[0] if args else "root", int(args[1]) if len(args) == 2 else 0
                )
                session = state.sessions.get(str(teacher))
                if session and session.step != "lesson_topic":
                    buttons = tuple(
                        (label, action)
                        for label, action in buttons
                        if not action.startswith("/topic_select ")
                    )
                notice(state, teacher, text, buttons=buttons)
        elif command == "/topic_select" and len(args) == 1 and isinstance(self.topics, TopicMenu):
            session = state.sessions.get(str(teacher))
            if session and session.step != "lesson_topic":
                raise ValueError("another dialog is active")
            topic = self.topics.selection(args[0])
            if session is None:
                session = Session(step="lesson_topic")
                state.sessions[str(teacher)] = session
            session.values["topic_label"] = self.topics.title(args[0])
            await self._input(unit, teacher, teacher, session, topic, ())
        elif command == "/lesson":
            state.sessions[str(teacher)] = Session(step="lesson_topic")
            notice(state, teacher, "Введите тему занятия.", buttons=(("Темы", "/topics"),))
        elif (command in ("/assessment", "/summary", "/context") and len(args) == 1) or (
            command == "/assessment" and len(args) == 2
        ):
            pupil = state.students[args[0]]
            if command == "/context":
                notice(
                    state,
                    teacher,
                    f"Журнал и краткий контекст ученика «{pupil.name}».",
                    files=context_files(pupil),
                    buttons=(("Составить проверочную", f"/assessment {pupil.id}"),),
                )
            elif command == "/summary":
                state.sessions[str(teacher)] = Session(
                    step="summary_input", values={"pupil": pupil.id}
                )
                notice(
                    state,
                    teacher,
                    f"Итог занятия для ученика «{pupil.name}». "
                    "Пришлите текст урока или субтитры TXT/SRT/VTT в UTF-8. "
                    "Пометьте реплики «Ученик:» и «Учитель:». Для аудио нужна расшифровка.",
                )
            else:
                ids, cards = issued_tasks(state, pupil.id)
                job = enqueue(
                    state,
                    teacher,
                    AgentAction.BUILD_ASSESSMENT,
                    lesson_count=int(args[1]) if len(args) == 2 else 15,
                    task_ids=sorted(ids),
                    tasks=[TaskCard(id=t.id, statement=t.statement) for t in cards],
                    student_id=pupil.id,
                    student_context=pupil.compact,
                    recent_topics=last_lesson_topics(pupil.journal),
                )
                notice(
                    state,
                    teacher,
                    f"{job_label(state, job)} поставлена в очередь.",
                    buttons=(("Проверить статус", f"/result {job.id}"),),
                )
        elif command in ("/history", "/status"):
            jobs = sorted(state.jobs.values(), key=lambda item: item.created_at, reverse=True)[:30]
            notice(
                state,
                teacher,
                "Последние запросы." if jobs else "Запросов пока нет.",
                buttons=tuple(
                    (
                        f"{index}. {job_label(state, job)[:45]} — {JOB_STATUS[job.status]}",
                        f"/result {job.id}",
                    )
                    for index, job in enumerate(jobs, 1)
                ),
            )
        elif command == "/send" and len(args) == 2:
            job, pupil = state.jobs[args[0]], state.students[args[1]]
            if (
                job.status != "ready"
                or not job.result
                or job.result.is_stub
                or not pupil.user_id
                or job.action not in (AgentAction.BUILD_LESSON, AgentAction.BUILD_ASSESSMENT)
            ):
                raise ValueError("not publishable")
            if job.student_id and job.student_id != pupil.id:
                raise ValueError("context belongs to another student")
            if job.published_to:
                notice(
                    state,
                    teacher,
                    "Эти материалы уже доставлены."
                    if job.delivered_to_student
                    else "Эти материалы уже поставлены в очередь доставки.",
                    buttons=(("Открыть материалы", f"/result {job.id}"),),
                )
                return
            if job.action == AgentAction.BUILD_ASSESSMENT and (
                job.context_revision != len(pupil.journal)
                or overlaps_issued(job.result, *issued_tasks(state, pupil.id))
            ):
                notice(
                    state,
                    teacher,
                    "После подготовки изменился контекст или часть задач уже выдана.",
                    buttons=(("Собрать новую проверочную", f"/assessment {pupil.id}"),),
                )
                return
            files = tuple(f for f in job.result.files if f.audience == "student")
            if not files:
                raise ValueError("no student files")
            job.published_to = pupil.id
            notice(
                state,
                pupil.user_id,
                f"Преподаватель прислал материалы. {job_label(state, job)}.",
                files=files,
                buttons=assignment_buttons(job) + (("Мои материалы", "/assignments"),),
                delivery_job_id=job.id,
            )
            notice(
                state,
                teacher,
                f"Материалы для ученика «{pupil.name}» поставлены в очередь доставки.",
                buttons=(
                    ("Открыть материалы", f"/result {job.id}"),
                    ("Составить занятие", "/lesson"),
                ),
            )
        elif command in ("/approve", "/correct", "/reject") and len(args) == 1:
            job = state.jobs[args[0]]
            if job.action != AgentAction.CHECK_HOMEWORK or job.status != "ready" or not job.result:
                raise ValueError("not review")
            if job.decision:
                notice(state, teacher, "Результат этой проверки уже утверждён.")
                return
            if command == "/approve" and not job.result.is_stub:
                self._decision(state, teacher, job, "approved", job.result.text)
            else:
                state.sessions[str(teacher)] = Session(
                    step="review_text",
                    values={
                        "job": job.id,
                        "decision": "rejected" if command == "/reject" else "corrected",
                    },
                )
                notice(
                    state,
                    teacher,
                    "Введите отзыв о работе. Ученик получит его после подтверждения.",
                )
        elif command == "/summary_text" and len(args) == 1:
            job = state.jobs[args[0]]
            if job.action != AgentAction.SUMMARIZE_LESSON or job.status != "ready" or job.approved:
                raise ValueError("not summary")
            state.sessions[str(teacher)] = Session(step="summary_long", values={"job": job.id})
            notice(
                state, teacher, "Введите итог этого занятия до 200 слов: темы, задачи, затруднения."
            )
        elif command == "/confirm_summary" and len(args) == 1:
            job = state.jobs[args[0]]
            if (
                job.action != AgentAction.SUMMARIZE_LESSON
                or not job.result
                or not job.result.summary
            ):
                raise ValueError("no summary")
            editing = state.sessions.get(str(teacher))
            if (
                editing
                and editing.step in ("summary_long", "summary_compact")
                and (editing.values["job"] == job.id)
            ):
                notice(state, teacher, "Завершите исправление итога и контекста или отмените ввод.")
                return
            if not job.approved:
                pupil = state.students[job.student_id]
                if job.context_revision != len(pupil.journal):
                    notice(
                        state,
                        teacher,
                        "Контекст уже изменился. Обновите черновик.",
                        buttons=(("Обновить черновик", f"/summary_text {job.id}"),),
                    )
                    return
                stamp = datetime.now(UTC).isoformat(timespec="seconds")
                pupil.journal.append(
                    f"Занятие {len(pupil.journal) + 1} · {stamp}\n{job.result.summary}"
                )
                pupil.compact = job.result.compact
                job.approved = True
            notice(
                state,
                teacher,
                "Контекст сохранён.",
                files=context_files(state.students[job.student_id]),
            )
        elif command in ("/result", "/retry") and len(args) == 1:
            self._result(state, teacher, state.jobs[args[0]], command)
        else:
            notice(state, teacher, TEACHER_HELP, buttons=TEACHER_MENU)

    async def _invite(self, unit: Unit, teacher: int, pupil: Pupil) -> None:
        token = secrets.token_urlsafe(24)
        await unit.invite(token, pupil.id)
        notice(
            unit.state,
            teacher,
            f"Передайте ученику «{pupil.name}» эту ссылку "
            f"(действует 7 дней): https://t.me/{self.bot_username}?start=join_{token}\n"
            "Когда ученик откроет ссылку, здесь появятся кнопки для подтверждения.",
            buttons=(("Мои ученики", "/students"), ("Добавить ученика", "/student")),
        )

    def _student(
        self, state: Workspace, user: int, pupil_id: str, command: str, args: list[str]
    ) -> None:
        if command == "/assignments" or (command in ("/submit", "/hint", "/result") and not args):
            operation = "/result" if command == "/assignments" else command
            page = 0
            if command == "/assignments" and args:
                page = int(args[0])
                operation = "/" + args[1] if len(args) == 2 else "/result"
                if page < 0 or operation not in ("/result", "/submit", "/hint"):
                    raise ValueError("invalid assignment page")
            jobs = sorted(state.jobs.values(), key=lambda job: job.created_at, reverse=True)
            issued = [job for job in jobs if job.published_to == pupil_id and job.result]
            start = page * 15
            buttons = tuple(
                (f"{index}. {job_label(state, job)[:55]}", f"{operation} {job.id}")
                for index, job in enumerate(issued[start : start + 15], start + 1)
            )
            if page > 0:
                buttons += (("Назад", f"/assignments {page - 1} {operation[1:]}"),)
            if start + 15 < len(issued):
                buttons += (("Дальше", f"/assignments {page + 1} {operation[1:]}"),)
            notice(
                state,
                user,
                "Выбери работу." if issued else "Преподаватель пока не выдал материалы.",
                buttons=buttons or STUDENT_MENU,
            )
        elif command in ("/submit", "/hint", "/result") and len(args) == 1:
            parent = state.jobs[args[0]]
            if parent.published_to != pupil_id or not parent.result:
                raise ValueError("not assigned")
            if command == "/hint" and hints_today(state, pupil_id) >= self.hint_limit:
                notice(
                    state,
                    user,
                    f"Лимит подсказок на сутки исчерпан ({self.hint_limit}). Попробуй ещё раз "
                    "сам или сдай решение — преподаватель разберёт ошибки.",
                    buttons=(("Сдать работу", f"/submit {parent.id}"),),
                )
            elif command == "/result":
                notice(
                    state,
                    user,
                    f"Твои материалы. {job_label(state, parent)}.",
                    files=tuple(f for f in parent.result.files if f.audience == "student"),
                    buttons=assignment_buttons(parent) + (("Все материалы", "/assignments"),),
                )
            else:
                state.sessions[str(user)] = Session(
                    step="submission" if command == "/submit" else "hint_input",
                    values={"parent": parent.id, "pupil": pupil_id},
                )
                notice(
                    state,
                    user,
                    "Пришли решение текстом, фото или документом. "
                    "После первого сообщения появится кнопка «Отправить на проверку»."
                    if command == "/submit"
                    else "Напиши номер задачи и расскажи, на каком шаге застрял.",
                )
        else:
            notice(state, user, STUDENT_HELP, buttons=STUDENT_MENU)

    @staticmethod
    def _result(state: Workspace, user: int, job: Job, command: str) -> None:
        if command == "/retry":
            if job.status != "failed":
                raise ValueError("not failed")
            job.status, job.attempts, job.error = "queued", 0, ""
            notice(
                state,
                user,
                f"{job_label(state, job)} снова в очереди.",
                buttons=(("Проверить статус", f"/result {job.id}"),),
            )
        elif job.result:
            buttons = (
                (("Выдать ученику", f"/choose {job.id}"),)
                if job.action in (AgentAction.BUILD_LESSON, AgentAction.BUILD_ASSESSMENT)
                and not job.published_to
                and not job.result.is_stub
                and any(file.audience == "student" for file in job.result.files)
                else ()
            )
            notice(
                state,
                user,
                f"{job_label(state, job)}. {job.result.text}",
                files=job.result.files,
                uploads=job.request.uploads if job.action == AgentAction.CHECK_HOMEWORK else (),
                buttons=buttons,
            )
        else:
            notice(
                state,
                user,
                f"{job_label(state, job)} — {JOB_STATUS[job.status]}.",
                buttons=(("Повторить запрос", f"/retry {job.id}"),)
                if job.status == "failed"
                else (("Проверить статус", f"/result {job.id}"),),
            )

    @staticmethod
    def _decision(state: Workspace, teacher: int, job: Job, decision: str, text: str) -> None:
        if job.decision:
            raise ValueError("already decided")
        pupil = state.students[job.student_id]
        if pupil.user_id is None:
            raise ValueError("not linked")
        job.decision = decision
        # Keep both original agent draft and separate teacher verdict for audit.
        job.teacher_verdict = text
        parent = state.jobs.get(job.parent_id)
        work = f" «{parent.request.topic}»" if parent and parent.request.topic else ""
        notice(
            state,
            pupil.user_id,
            f"Преподаватель проверил твою работу{work}.\n{text}",
            buttons=(("Мои материалы", "/assignments"),),
        )
        notice(
            state,
            teacher,
            f"Отзыв для ученика «{pupil.name}» поставлен в очередь доставки.",
            buttons=(("История запросов", "/history"),),
        )

    @staticmethod
    def _transcript_pupils(state: Workspace, teacher: int, token: str) -> None:
        notice(
            state,
            teacher,
            "Расшифровка получена. Для какого ученика подготовить итог занятия?",
            buttons=tuple(
                (pupil.name, f"/transcript_for {token} {pupil.id}")
                for pupil in state.students.values()
            ),
        )

    def _stage_transcript(
        self, state: Workspace, teacher: int, text: str, uploads: tuple[Upload, ...]
    ) -> None:
        if not state.students:
            state.sessions.pop(str(teacher), None)
            notice(
                state,
                teacher,
                "Сначала добавьте ученика, затем пришлите расшифровку ещё раз.",
                buttons=(("Добавить ученика", "/student"),),
            )
            return
        token = new_id()
        values = {"token": token, "work": "" if uploads else text}
        if uploads:
            values["upload"] = uploads[0].model_dump_json()
        state.sessions[str(teacher)] = Session(step="summary_pick", values=values)
        self._transcript_pupils(state, teacher, token)

    @staticmethod
    def _queue_summary(
        state: Workspace, teacher: int, pupil: Pupil, text: str, uploads: tuple[Upload, ...]
    ) -> None:
        job = enqueue(
            state,
            teacher,
            AgentAction.SUMMARIZE_LESSON,
            student_id=pupil.id,
            work="" if uploads else text,
            uploads=uploads,
            student_context=pupil.compact,
        )
        del state.sessions[str(teacher)]
        notice(
            state,
            teacher,
            f"{job_label(state, job)} поставлен в очередь.",
            buttons=(("Проверить статус", f"/result {job.id}"),),
        )

    async def _input(
        self,
        unit: Unit,
        teacher: int,
        user: int,
        session: Session,
        text: str,
        uploads: tuple[Upload, ...],
    ) -> None:
        state, values = unit.state, session.values
        if session.step == "student_name":
            if not 1 <= len(text.strip()) <= 100:
                raise ValueError("name")
            values["name"], session.step = text.strip(), "student_username"
            notice(
                state,
                user,
                "Введи Telegram @username ученика или пропусти этот шаг.",
                buttons=(("Пропустить", "/skip_username"),),
            )
        elif session.step == "student_username":
            username = text.strip().removeprefix("@").removeprefix("https://t.me/")
            if username != "-" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", username):
                raise ValueError("username")
            pupil = Pupil(id=new_id(), name=values["name"], username=username)
            state.students[pupil.id] = pupil
            del state.sessions[str(user)]
            await self._invite(unit, teacher, pupil)
        elif session.step == "lesson_topic":
            if not 1 <= len(text.strip()) <= 200:
                raise ValueError("topic")
            values["topic"], session.step = text.strip(), "lesson_counts"
            title = values.get("topic_label", values["topic"])
            notice(
                state,
                user,
                f"Тема: {title}.\nСколько задач на занятие и на ДЗ? Два числа через пробел. "
                "Занятие: 1–30; ДЗ: 0–20.",
            )
        elif session.step == "lesson_counts":
            counts = text.split()
            if len(counts) != 2:
                raise ValueError("counts")
            request = ToolRequest(
                request_id="preview",
                topic=values["topic"],
                lesson_count=int(counts[0]),
                homework_count=int(counts[1]),
            )
            values.update(lesson=str(request.lesson_count), homework=str(request.homework_count))
            session.step = "lesson_confirm"
            title = values.get("topic_label", request.topic)
            notice(
                state,
                user,
                f"Тема: {title}. Занятие: {request.lesson_count}; "
                f"ДЗ: {request.homework_count}. Без контекста ученика. Подтвердить?",
                buttons=(("Подтвердить", "/confirm"), ("Отмена", "/cancel")),
            )
        elif session.step == "lesson_confirm" and text == "/confirm":
            job = enqueue(
                state,
                user,
                AgentAction.BUILD_LESSON,
                topic=values["topic"],
                lesson_count=int(values["lesson"]),
                homework_count=int(values["homework"]),
            )
            del state.sessions[str(user)]
            notice(
                state,
                user,
                f"{job_label(state, job)} поставлено в очередь.",
                buttons=(("Проверить статус", f"/result {job.id}"),),
            )
        elif session.step in ("summary_input", "summary_upload"):
            if uploads and not is_transcript_attachment(uploads):
                notice(
                    state,
                    user,
                    "Пришлите один файл TXT, SRT или VTT либо вставьте расшифровку текстом.",
                )
                return
            if not uploads and (not text.strip() or text == "/done"):
                raise ValueError("empty transcript")
            if session.step == "summary_upload":
                self._stage_transcript(state, teacher, text, uploads)
            else:
                self._queue_summary(state, teacher, state.students[values["pupil"]], text, uploads)
        elif session.step == "summary_pick":
            self._transcript_pupils(state, teacher, values["token"])
        elif session.step in ("submission", "hint_input"):
            if uploads and session.step == "hint_input":
                raise ValueError("text hint only")
            if text != "/done":
                values["work"] = (
                    values.get("work", "") + ("\n" if values.get("work") else "") + text
                )
                previous = json.loads(values.get("uploads", "[]"))
                previous.extend(u.model_dump() for u in uploads)
                if len(previous) > 10 or len(values["work"]) > 100000:
                    raise ValueError("too much input")
                values["uploads"] = json.dumps(previous)
            if session.step == "submission" and text != "/done":
                notice(
                    state,
                    user,
                    "Добавлено. Можно прислать ещё файл или отправить работу на проверку.",
                    buttons=(("Отправить на проверку", "/done"),),
                )
                return
            if not values.get("work", "").strip() and not json.loads(values.get("uploads", "[]")):
                raise ValueError("empty input")
            action = (
                AgentAction.CHECK_HOMEWORK
                if session.step == "submission"
                else AgentAction.GIVE_HINT
            )
            parent = state.jobs.get(values.get("parent", ""))
            ids = (
                (parent.result.homework_ids or parent.result.lesson_ids)
                if parent and parent.result
                else ()
            )
            job = enqueue(
                state,
                user,
                action,
                student_id=values["pupil"],
                parent_id=values.get("parent", ""),
                work=values.get("work", ""),
                uploads=json.loads(values.get("uploads", "[]")),
                task_ids=ids,
                tasks=tuple(
                    TaskCard(
                        id=t.id,
                        statement=t.statement,
                        solution=t.solution,
                    )
                    for t in (
                        (parent.result.homework_tasks or parent.result.lesson_tasks)
                        if parent and parent.result
                        else ()
                    )
                ),
                previous_hints=past_hints(state, values["pupil"], values.get("parent", ""))
                if action == AgentAction.GIVE_HINT
                else (),
            )
            del state.sessions[str(user)]
            if action == AgentAction.CHECK_HOMEWORK:
                notice(
                    state,
                    user,
                    "Работа принята. Преподаватель получит её на проверку.",
                    buttons=(("Мои материалы", "/assignments"),),
                )
            else:
                notice(
                    state,
                    user,
                    "Запрос на подсказку принят.",
                    buttons=(("Мои материалы", "/assignments"),),
                )
        elif session.step == "review_text":
            if not 1 <= len(text.strip()) <= 4000:
                raise ValueError("verdict")
            values["text"], session.step = text, "review_confirm"
            notice(
                state,
                user,
                "Отправить ученику этот результат?\n" + text,
                buttons=(("Подтвердить", "/confirm"), ("Отмена", "/cancel")),
            )
        elif session.step == "review_confirm" and text == "/confirm":
            del state.sessions[str(user)]
            self._decision(
                state, teacher, state.jobs[values["job"]], values["decision"], values["text"]
            )
        elif session.step == "summary_long":
            if not 1 <= len(text.strip()) <= 12000 or len(text.split()) > 200:
                raise ValueError("summary")
            values["summary"], session.step = text, "summary_compact"
            current_job = state.jobs[values["job"]]
            current_pupil = state.students[current_job.student_id]
            values["context_revision"] = str(len(current_pupil.journal))
            current = current_pupil.compact
            notice(
                state,
                user,
                "Введите обновлённый краткий контекст ученика целиком (до 6000 символов). "
                "Сохраните сведения прошлых занятий. Для проверочной укажите отдельной строкой "
                "«Пройдено: код или название темы».\nТекущий контекст:\n" + current,
                buttons=(("Темы", "/topics"),),
            )
        elif session.step == "summary_compact":
            if not 1 <= len(text.strip()) <= 6000:
                raise ValueError("compact")
            job = state.jobs[values["job"]]
            assert job.result is not None
            from prepa.schemas.tutoring import ToolResult

            job.result = ToolResult.model_validate(
                {**job.result.model_dump(), "summary": values["summary"], "compact": text}
            )
            # Older pending edits kept this revision on the job itself.
            job.context_revision = int(values.get("context_revision", str(job.context_revision)))
            del state.sessions[str(user)]
            notice(
                state,
                user,
                "Сохранить итог занятия и обновить краткий контекст?\n"
                + values["summary"]
                + "\n\nКраткий контекст:\n"
                + text,
                buttons=(("Сохранить", "/confirm_summary " + job.id),),
            )
        else:
            notice(state, user, "Завершите текущий шаг или отмените ввод.")
