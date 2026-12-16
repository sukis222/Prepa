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
    TeacherIntent,
    ToolRequest,
    Upload,
)
from prepa.tutoring.assessment import last_lesson_topics, overlaps_issued
from prepa.tutoring.catalog import (
    EXAM_PART_TITLES,
    LocalCatalog,
    exam_numbers,
    exam_topic_numbers,
    full_exam_part,
    is_broad_topic,
)
from prepa.tutoring.homework import HOMEWORK_PRACTICE
from prepa.tutoring.progress import NOT_COMPLETED, topic_progress
from prepa.tutoring.repository import Repository, Unit
from prepa.tutoring.state import Job, Notice, Pupil, Session, Workspace
from prepa.tutoring.summary import has_transcript_roles, is_transcript_attachment
from prepa.tutoring.topic_resolution import LessonTopicResolution, resolve_lesson_topics
from prepa.tutoring.topics import TopicMenu

TEACHER_HELP = "Меню преподавателя. Выберите, что хотите сделать."
STUDENT_HELP = "Меню ученика. Здесь можно открыть материалы, сдать работу или попросить подсказку."
STUDENT_UNSUPPORTED = (
    "Не получилось понять, чем помочь. Если нужна подсказка, напиши номер задачи "
    "и расскажи, где застрял. Сдать работу или выбрать другое действие можно кнопками ниже."
)
TEACHER_MENU = (
    ("Составить занятие", "/lesson"),
    ("Проверочные", "/assessment"),
    ("Отправить транскрибацию", "/transcript"),
    ("Ученики", "/students"),
    ("Статус", "/status"),
    ("История", "/history"),
)
STUDENT_MENU = (
    ("Мои материалы", "/assignments"),
    ("Статус", "/status"),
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
LESSON_FIELDS = {
    "topic": "topics",
    "pupil": "pupil",
    "lesson": "lesson_count",
    "homework": "homework_count",
}


def lesson_missing(session: Session) -> tuple[str, ...]:
    return tuple(
        field
        for key, field in LESSON_FIELDS.items()
        if key not in session.values and (key != "pupil" or session.values.get("natural"))
    )


def resolve_lesson_pupil(state: Workspace, query: str) -> Pupil | None:
    def normalize(value: str) -> str:
        return " ".join(value.casefold().replace("ё", "е").split())

    name = normalize(query)
    if not name:
        return None
    names = {pupil.id: normalize(pupil.name) for pupil in state.students.values()}
    if name.startswith("@"):
        matches = [p for p in state.students.values() if normalize(p.username) == name[1:]]
    else:
        matches = [p for p in state.students.values() if names[p.id] == name]
        if not matches:
            matches = [p for p in state.students.values() if names[p.id].startswith(name + " ")]
    return matches[0] if len(matches) == 1 else None


def pupil_buttons(
    pupils: list[Pupil], selection: str, pagination: str, page: int
) -> tuple[tuple[str, str], ...]:
    size = 15
    if not 0 <= page <= max(0, (len(pupils) - 1) // size):
        raise ValueError("invalid student page")
    start = page * size
    buttons = tuple((p.name, f"{selection} {p.id}") for p in pupils[start : start + size])
    if page:
        buttons += (("Назад", f"{pagination} {page - 1}"),)
    if start + size < len(pupils):
        buttons += (("Дальше", f"{pagination} {page + 1}"),)
    return buttons


def job_label(state: Workspace, job: Job) -> str:
    label = JOB_LABELS.get(job.action, "Запрос")
    pupil = state.students.get(job.student_id)
    if job.request.topic:
        label += f" «{job.request.topic_label or job.request.topic}»"
    if pupil:
        label += f" ({pupil.name})"
    return label


def assignment_buttons(job: Job) -> tuple[tuple[str, str], ...]:
    return (
        ("Сдать работу", f"/submit {job.id}"),
        ("Попросить подсказку", f"/hint {job.id}"),
    )


def latest_submission(state: Workspace, pupil_id: str, parent_id: str = "") -> Job | None:
    return max(
        (
            job
            for job in state.jobs.values()
            if job.action == AgentAction.CHECK_HOMEWORK
            and job.student_id == pupil_id
            and (not parent_id or job.parent_id == parent_id)
        ),
        key=lambda job: job.created_at,
        default=None,
    )


def submission_status(job: Job | None) -> str:
    if job is None:
        return "Ещё не отправлено на проверку."
    if job.decision == "revise":
        return "На доработке."
    if job.decision:
        return "Проверено."
    if job.status == "failed":
        return "Проверку нужно повторить."
    return "На проверке."


def homework_status(state: Workspace, pupil_id: str) -> tuple[Job | None, Job | None]:
    """Find the most recently issued homework and whether its submission reached the queue."""
    assignment = max(
        (
            job
            for job in state.jobs.values()
            if job.action == AgentAction.BUILD_LESSON
            and job.published_to == pupil_id
            and job.delivered_to_student
            and job.result
            and (
                job.result.homework_ids
                or job.result.homework_tasks
                or any(file.section == "homework" for file in job.result.files)
            )
        ),
        key=lambda job: job.delivered_at or job.created_at,
        default=None,
    )
    submitted = latest_submission(state, pupil_id, assignment.id) if assignment else None
    return assignment, submitted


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
    transient: bool = False,
) -> None:
    if str(user_id) in state.sessions and not any(command == "/cancel" for _, command in buttons):
        buttons += (("Отмена", "/cancel"),)
    item = Notice(
        id=new_id(),
        recipient=user_id,
        text=text,
        files=files,
        uploads=uploads,
        buttons=buttons,
        delivery_job_id=delivery_job_id,
        transient=transient and not (files or uploads or delivery_job_id),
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


def context_files(
    pupil: Pupil, syllabus: dict[str, str] | None = None, progress: dict[str, str] | None = None
) -> tuple[StoredFile, ...]:
    syllabus = syllabus or {}
    progress = progress or {}
    studied = dict.fromkeys(
        topic for entry in pupil.journal if (topic := last_lesson_topics([entry]))
    )
    study_order = "\n".join(f"- {topic}" for topic in studied)
    covered = "\n".join(
        f"- {code}. {syllabus.get(code, code)} — {status}" for code, status in progress.items()
    )
    compact = "\n\n".join(
        filter(
            None,
            (
                pupil.compact,
                f"## Темы занятий по порядку\n{study_order}" if study_order else "",
                f"## Подтверждённые результаты\n{covered}" if covered else "",
            ),
        )
    )
    statuses = "\n".join(
        f"- {code}. {title} — **{progress.get(code, NOT_COMPLETED)}**"
        for code, title in syllabus.items()
    )
    return tuple(
        StoredFile(
            name=name,
            content_base64=base64.b64encode(text.encode()).decode(),
            audience="teacher",
            section="context",
        )
        for name, text in (
            (
                "Краткий контекст.md",
                compact or "Подтверждённого краткого контекста пока нет.",
            ),
            ("Статусы тем.md", statuses or "Темы пока не загружены."),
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
        catalog: LocalCatalog | None = None,
        *,
        task_topics: dict[str, tuple[str, ...]] | None = None,
        access_code: str = "",
    ):
        self.repository, self.teacher_ids = repository, teacher_ids
        # Demo access: /start teacher_<code> makes any unbound account a teacher.
        self.access_code = access_code
        self.bot_username, self.topics, self.llm = bot_username, topics, llm
        self.hint_limit = hint_limit
        self.catalog = catalog
        self.task_topics = task_topics or {}

    def _context_files(self, state: Workspace, pupil: Pupil) -> tuple[StoredFile, ...]:
        syllabus = self.topics.syllabus() if isinstance(self.topics, TopicMenu) else {}
        return context_files(pupil, syllabus, topic_progress(state, pupil.id, self.task_topics))

    def _assessment_context(self, state: Workspace, pupil: Pupil) -> str:
        compact = pupil.compact
        lines = set(compact.splitlines())
        for code in topic_progress(state, pupil.id, self.task_topics):
            line = f"{HOMEWORK_PRACTICE} {code}"
            combined = "\n".join(filter(None, (compact, line)))
            if line not in lines and len(combined) <= 6000:
                compact = combined
        return compact

    def teacher_allowed(self, user_id: int) -> bool:
        return self.teacher_ids is None or user_id in self.teacher_ids

    async def is_teacher(self, user_id: int) -> bool:
        """Allowlisted, or joined with the demo access code while it is enabled."""
        if self.teacher_allowed(user_id):
            return True
        return bool(self.access_code) and await self.repository.granted(user_id)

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
        if text.startswith("/start teacher_"):
            code = text.removeprefix("/start teacher_").strip()
            valid = bool(self.access_code) and secrets.compare_digest(
                code.encode(), self.access_code.encode()
            )
            if not valid:
                return "Код доступа преподавателя неверный или вход по коду выключен."
            if binding is not None:
                return "Этот аккаунт привязан как ученик. Для роли преподавателя нужен другой."
            if not await self.is_teacher(user_id):
                async with self.repository.transaction(user_id) as unit:
                    unit.state.granted_by_code = True
            text = "/start"
        if text.startswith("/start join_"):
            token = text.removeprefix("/start join_")
            invitation = await self.repository.invitation(token)
            if invitation is None or binding is not None:
                return "Приглашение недоступно или аккаунт уже привязан."
            teacher_id, student_id = invitation
            if not await self.is_teacher(teacher_id):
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
        if not student_id and not await self.is_teacher(user_id):
            return "Для входа ученика откройте приглашение преподавателя."
        incoming_text = text
        student_unsupported = False
        lesson_intent: TeacherIntent | None = None
        topic_resolution: LessonTopicResolution | None = None
        session: Session | None = None
        lesson_followup = False
        # Free-text intent recognition is optional. The model cannot execute a tool or set identity.
        if self.llm and text and not text.startswith("/") and not uploads:
            async with self.repository.transaction(teacher_id) as unit:
                if event_id in unit.state.processed:
                    return None
                session = unit.state.sessions.get(str(user_id))
                latest = latest_submission(unit.state, student_id) if student_id else None
            idle = session is None
            lesson_topic = not student_id and session is not None and session.step == "lesson_topic"
            missing = (
                lesson_missing(session)
                if not student_id and session and session.values.get("natural")
                else ()
            )
            lesson_followup = bool(missing)
            if (
                (idle or lesson_topic or lesson_followup)
                and not (student_id and (session or latest and latest.decision == "revise"))
                and (student_id or not has_transcript_roles(text))
            ):
                try:
                    intent = await classify_intent(
                        self.llm,
                        "student" if student_id else "teacher",
                        text,
                        missing=missing,
                        chapters=(
                            self.topics.lesson_chapters()
                            if not student_id and isinstance(self.topics, TopicMenu)
                            else None
                        ),
                    )
                    if intent.action == "unsupported":
                        student_unsupported = True
                    elif isinstance(intent, TeacherIntent) and intent.action == "lesson":
                        lesson_intent = intent
                        part_before = (
                            int(session.values["part"])
                            if session and "part" in session.values
                            else None
                        )
                        explicit_numbers = exam_topic_numbers(text)
                        phrases = (
                            tuple(f"ЕГЭ {number}" for number in explicit_numbers)
                            if explicit_numbers
                            else intent.topics
                        )
                        if (
                            not phrases
                            and session
                            and intent.exam_part is not None
                            and intent.exam_part != part_before
                        ):
                            label = session.values.get("topic_label") or session.values.get(
                                "topic", ""
                            )
                            phrases = tuple(value.strip() for value in label.split(";") if value)
                        if phrases and isinstance(self.topics, TopicMenu):
                            topic_resolution = await resolve_lesson_topics(
                                self.topics,
                                phrases,
                                intent.chapters,
                                intent.exam_part or part_before,
                                self.llm,
                            )
                    elif idle:
                        text = "/" + intent.action
                except (ValueError, TimeoutError, LLMError):
                    # Preserve the event and give the actor buttons even if the model fails.
                    if idle:
                        text = "/help"
        async with self.repository.transaction(teacher_id) as unit:
            state = unit.state
            if event_id in state.processed:
                return None
            snapshot = Workspace.model_validate(state.model_dump())
            command_session = state.sessions.get(str(user_id))
            try:
                if student_unsupported:
                    notice(state, user_id, STUDENT_UNSUPPORTED, buttons=STUDENT_MENU)
                elif lesson_intent or lesson_followup:
                    if state.sessions.get(str(user_id)) == session:
                        active = session or Session(step="lesson_topic", values={"natural": "1"})
                        state.sessions[str(user_id)] = active
                        if lesson_intent:
                            self._apply_lesson_intent(
                                state, active, lesson_intent, topic_resolution
                            )
                        self._lesson_preview(state, user_id, active)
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
            message_prefix = f"message:{user_id}:"
            message_number = event_id.removeprefix(message_prefix)
            if (
                message_number != event_id
                and message_number.isascii()
                and message_number.isdecimal()
                and len(message_number) <= 10
                and not uploads
                and not has_transcript_roles(incoming_text)
                and (
                    incoming_text.startswith("/")
                    or (
                        command_session is not None
                        and not command_session.step.startswith("summary")
                        and command_session.step != "submission"
                    )
                    or lesson_intent is not None
                )
            ):
                pending = state.consumed_messages.setdefault(user_id, [])
                pending.append(int(message_number))
                del pending[:-100]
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
        if pupil_id and session is None and not command.startswith("/"):
            latest = latest_submission(state, pupil_id)
            if latest and latest.decision == "revise":
                parent = state.jobs.get(latest.parent_id)
                if parent and parent.published_to == pupil_id and parent.result:
                    session = Session(
                        step="submission", values={"parent": parent.id, "pupil": pupil_id}
                    )
                    state.sessions[str(user)] = session
        if command == "/cancel":
            state.sessions.pop(str(user), None)
            notice(
                state,
                user,
                "Ввод отменён. Уже подтверждённые задания продолжают выполняться.",
                transient=True,
            )
            return
        if command in ("/start", "/help", "/teacher"):
            state.sessions.pop(str(user), None)
            notice(
                state,
                user,
                TEACHER_HELP if teacher_role else STUDENT_HELP,
                buttons=TEACHER_MENU if teacher_role else STUDENT_MENU,
                transient=True,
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
        if not args and command in ("/assessment", "/students", "/status", "/history"):
            state.sessions.pop(str(teacher), None)
        if command in ("/student", "/add_student"):
            state.sessions[str(teacher)] = Session(step="student_name")
            notice(state, teacher, "Как зовут ученика?", transient=True)
        elif command == "/transcript" and not args:
            state.sessions[str(teacher)] = Session(step="summary_upload")
            notice(
                state,
                teacher,
                "Пришлите транскрибацию текстом или одним файлом TXT, SRT или VTT. "
                "Затем выберите ученика.",
                transient=True,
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
                transient=True,
            )
        elif command == "/choose" and len(args) in (1, 2):
            job = state.jobs[args[0]]
            if (
                job.status != "ready"
                or not job.result
                or not any(f.audience == "student" for f in job.result.files)
                or job.result.is_stub
            ):
                raise ValueError("not ready")
            recipients = [
                p
                for p in state.students.values()
                if p.user_id and (not job.student_id or job.student_id == p.id)
            ]
            buttons = pupil_buttons(
                recipients,
                f"/send {job.id}",
                f"/choose {job.id}",
                int(args[1]) if len(args) == 2 else 0,
            )
            notice(
                state,
                teacher,
                "Кому выдать материалы?" if recipients else "Подходящих подключённых учеников нет.",
                buttons=buttons or (("Ученики", "/students"),),
                transient=True,
            )
        elif command in ("/lesson_pupil", "/lesson_pupils") and len(args) == 1:
            session = state.sessions.get(str(teacher))
            if not session or "pupil" not in lesson_missing(session):
                raise ValueError("no pupil requested")
            if command == "/lesson_pupil":
                session.values["pupil"] = state.students[args[0]].id
                session.values.pop("pupil_query", None)
                self._lesson_preview(state, teacher, session)
            else:
                self._lesson_preview(state, teacher, session, pupil_page=int(args[0]))
        elif command == "/students" and len(args) <= 1:
            page = int(args[0]) if args else 0
            if page < 0:
                raise ValueError("invalid student page")
            pupils = list(state.students.values())
            start = page * 15
            buttons = tuple((p.name, f"/pupil {p.id}") for p in pupils[start : start + 15])
            if page:
                buttons += (("Назад", f"/students {page - 1}"),)
            if start + 15 < len(pupils):
                buttons += (("Дальше", f"/students {page + 1}"),)
            notice(
                state,
                teacher,
                "Выберите ученика." if pupils else "Учеников пока нет.",
                buttons=buttons + (("Добавить ученика", "/student"),),
                transient=True,
            )
        elif command == "/pupil" and len(args) == 1:
            pupil = state.students[args[0]]
            assignment, submitted = homework_status(state, pupil.id)
            title = assignment.request.topic_label or assignment.request.topic if assignment else ""
            status = (
                f"Текущее ДЗ: {title or 'занятие по физике'}. " + submission_status(submitted)
                if assignment
                else "Выданного домашнего задания пока нет."
            )
            buttons = (
                ("Посмотреть контекст", f"/context {pupil.id}"),
                ("Добавить контекст", f"/context_add {pupil.id}"),
                ("Отправить транскрибацию", f"/summary {pupil.id}"),
            )
            if assignment:
                buttons += (("Открыть ДЗ", f"/result {assignment.id}"),)
            if not pupil.user_id:
                buttons += (("Создать приглашение", f"/invite {pupil.id}"),)
            account = "Аккаунт подключён." if pupil.user_id else "Аккаунт ещё не подключён."
            notice(
                state,
                teacher,
                f"{pupil.name}\n{account}\n{status}",
                buttons=buttons + (("Все ученики", "/students"),),
                transient=True,
            )
        elif command == "/context_add" and len(args) == 1:
            pupil = state.students[args[0]]
            state.sessions[str(teacher)] = Session(step="context_note", values={"pupil": pupil.id})
            notice(
                state,
                teacher,
                f"Введите заметку для ученика «{pupil.name}». "
                "Для проверочных отмечайте освоенные темы строкой «Пройдено: …».",
                transient=True,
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
                buttons=(("Ученики", "/students"),)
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
                notice(state, teacher, self.topics, transient=True)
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
                notice(state, teacher, text, buttons=buttons, transient=True)
        elif command == "/topic_option" and len(args) == 2:
            session = state.sessions.get(str(teacher))
            if (
                session is None
                or session.step != "lesson_topic"
                or session.values.get("option_token") != args[0]
            ):
                raise ValueError("stale topic option")
            options = json.loads(session.values["topic_options"])
            index = int(args[1])
            if not 0 <= index < len(options):
                raise ValueError("invalid topic option")
            code, title = options[index]
            self._apply_topic_resolution(session, LessonTopicResolution({code: title}))
            self._lesson_preview(state, teacher, session)
        elif command == "/topic_any_part" and not args and isinstance(self.topics, TopicMenu):
            session = state.sessions.get(str(teacher))
            if not session or session.step != "lesson_topic" or "part" not in session.values:
                raise ValueError("no part to clear")
            session.values.pop("part")
            if topic_missing := session.values.get("topic_missing"):
                phrases = tuple(
                    topic.strip() for topic in topic_missing.split(";") if topic.strip()
                )
                resolution = await resolve_lesson_topics(self.topics, phrases, (), None, None)
                self._apply_topic_resolution(session, resolution)
            self._lesson_preview(state, teacher, session)
        elif command == "/topic_select" and len(args) == 1 and isinstance(self.topics, TopicMenu):
            session = state.sessions.get(str(teacher))
            if session and session.step != "lesson_topic":
                raise ValueError("another dialog is active")
            topic = self.topics.selection(args[0])
            if session is None:
                session = Session(step="lesson_topic")
                state.sessions[str(teacher)] = session
            part = int(session.values["part"]) if "part" in session.values else None
            resolution = await resolve_lesson_topics(self.topics, (topic,), (), part, None)
            self._apply_topic_resolution(session, resolution)
            self._lesson_preview(state, teacher, session)
        elif command == "/lesson":
            state.sessions[str(teacher)] = Session(step="lesson_topic")
            notice(
                state,
                teacher,
                "Введите тему занятия. Несколько тем разделяйте точкой с запятой. "
                "Укажите часть ЕГЭ и количество задач, если они уже известны.",
                buttons=(("Темы", "/topics"),),
                transient=True,
            )
        elif (command in ("/assessment", "/summary", "/context") and len(args) == 1) or (
            command == "/assessment" and len(args) == 2
        ):
            pupil = state.students[args[0]]
            if command == "/context":
                notice(
                    state,
                    teacher,
                    f"Краткий контекст и статусы тем ученика «{pupil.name}».",
                    files=self._context_files(state, pupil),
                    buttons=(("К карточке ученика", f"/pupil {pupil.id}"),),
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
                    "Пометьте реплики «Ученик:» и «Учитель:». Для аудио нужна транскрибация.",
                    transient=True,
                )
            else:
                ids, cards = issued_tasks(state, pupil.id)
                enqueue(
                    state,
                    teacher,
                    AgentAction.BUILD_ASSESSMENT,
                    lesson_count=int(args[1]) if len(args) == 2 else 15,
                    task_ids=sorted(ids),
                    tasks=[TaskCard(id=t.id, statement=t.statement) for t in cards],
                    student_id=pupil.id,
                    student_context=self._assessment_context(state, pupil),
                    recent_topics=last_lesson_topics(pupil.journal),
                )
        elif command == "/status" and not args:
            outstanding: list[str] = []
            for pupil in state.students.values():
                assignment, submitted = homework_status(state, pupil.id)
                if assignment and (not submitted or submitted.decision == "revise"):
                    title = assignment.request.topic_label or assignment.request.topic
                    outstanding.append(f"• {pupil.name} — {title or 'занятие по физике'}")
            notice(
                state,
                teacher,
                "Ещё не сдали текущее ДЗ:\n" + "\n".join(outstanding)
                if outstanding
                else "Учеников с несданным текущим ДЗ нет.",
                buttons=(("Ученики", "/students"),),
                transient=True,
            )
        elif command == "/history":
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
                transient=True,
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
        elif (
            command in ("/approve", "/all_correct", "/correct", "/reject", "/revise")
            and len(args) == 1
        ):
            job = state.jobs[args[0]]
            if job.action != AgentAction.CHECK_HOMEWORK or job.status != "ready" or not job.result:
                raise ValueError("not review")
            if job.decision:
                notice(state, teacher, "Результат этой проверки уже утверждён.")
                return
            if command == "/all_correct":
                self._decision(state, teacher, job, "all_correct", "Все задачи решены верно.")
            elif command in ("/approve", "/revise") and not job.result.is_stub:
                self._decision(
                    state,
                    teacher,
                    job,
                    "revise" if command == "/revise" else "approved",
                    job.result.text,
                )
            else:
                state.sessions[str(teacher)] = Session(
                    step="review_text",
                    values={
                        "job": job.id,
                        "decision": {"/reject": "rejected", "/revise": "revise"}.get(
                            command, "corrected"
                        ),
                    },
                )
                notice(
                    state,
                    teacher,
                    "Введите отзыв о работе. Ученик получит его после подтверждения.",
                    transient=True,
                )
        elif command == "/summary_text" and len(args) == 1:
            job = state.jobs[args[0]]
            if job.action != AgentAction.SUMMARIZE_LESSON or job.status != "ready" or job.approved:
                raise ValueError("not summary")
            state.sessions[str(teacher)] = Session(step="summary_long", values={"job": job.id})
            notice(
                state,
                teacher,
                "Введите итог этого занятия до 200 слов: темы, задачи, затруднения.",
                transient=True,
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
                lesson_number = 1 + sum(entry.startswith("Занятие ") for entry in pupil.journal)
                pupil.journal.append(f"Занятие {lesson_number} · {stamp}\n{job.result.summary}")
                pupil.compact = job.result.compact
                job.approved = True
            notice(
                state,
                teacher,
                "Контекст сохранён.",
                files=self._context_files(state, state.students[job.student_id]),
            )
        elif command in ("/result", "/retry") and len(args) == 1:
            self._result(state, teacher, state.jobs[args[0]], command)
        else:
            notice(state, teacher, TEACHER_HELP, buttons=TEACHER_MENU, transient=True)

    async def _invite(self, unit: Unit, teacher: int, pupil: Pupil) -> None:
        token = secrets.token_urlsafe(24)
        await unit.invite(token, pupil.id)
        notice(
            unit.state,
            teacher,
            f"Передайте ученику «{pupil.name}» эту ссылку "
            f"(действует 7 дней): https://t.me/{self.bot_username}?start=join_{token}\n"
            "Когда ученик откроет ссылку, здесь появятся кнопки для подтверждения.",
            buttons=(("Ученики", "/students"),),
        )

    def _student(
        self, state: Workspace, user: int, pupil_id: str, command: str, args: list[str]
    ) -> None:
        if command == "/status" and not args:
            assignment, attempt = homework_status(state, pupil_id)
            notice(
                state,
                user,
                f"{job_label(state, assignment)}. {submission_status(attempt)}"
                if assignment
                else "Выданного домашнего задания пока нет.",
                buttons=assignment_buttons(assignment) if assignment else (),
                transient=True,
            )
        elif command == "/assignments" or (command in ("/submit", "/hint", "/result") and not args):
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
                transient=True,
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
                    f"Твои материалы. {job_label(state, parent)}. "
                    f"{submission_status(latest_submission(state, pupil_id, parent.id))}",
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
                    transient=True,
                )
        else:
            notice(state, user, STUDENT_HELP, buttons=STUDENT_MENU, transient=True)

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
                transient=True,
            )
        elif job.result:
            buttons = (
                (("Отправить ученику", f"/choose {job.id}"),)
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
                transient=True,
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
        if (
            decision != "revise"
            and parent
            and parent.action == AgentAction.BUILD_LESSON
            and parent.published_to == pupil.id
            and parent.result
            and (parent.result.homework_ids or parent.result.homework_tasks)
            and not any(
                item.action == AgentAction.SUMMARIZE_LESSON
                and item.parent_id == parent.id
                and item.student_id == pupil.id
                and item.approved
                for item in state.jobs.values()
            )
        ):
            stamp = datetime.now(UTC).isoformat(timespec="seconds")
            title = parent.request.topic_label or parent.request.topic
            pupil.journal.append(f"Проверка ДЗ · {stamp}\nЗанятие: {title}\n{text}")
            compact = pupil.compact.splitlines()
            evidence = (
                job.result.compact.splitlines() if decision == "approved" and job.result else []
            )
            # Keep appending only complete lines and preserve existing profile entries.
            for line in evidence:
                if line not in compact and len("\n".join((*compact, line))) <= 6000:
                    compact.append(line)
            pupil.compact = "\n".join(compact)
        title = parent.request.topic_label or parent.request.topic if parent else ""
        work = f" «{title}»" if title else ""
        revision = decision == "revise"
        notice(
            state,
            pupil.user_id,
            (
                f"Преподаватель вернул работу{work} на доработку.\n{text}"
                if revision
                else f"Преподаватель проверил твою работу{work}.\n{text}"
            ),
            buttons=(("Мои материалы", "/assignments"),)
            + (
                (
                    ("Сдать повторно", f"/submit {parent.id}"),
                    ("Открыть задание", f"/result {parent.id}"),
                )
                if parent and parent.published_to == pupil.id
                else ()
            ),
        )
        notice(
            state,
            teacher,
            f"Отзыв для ученика «{pupil.name}» поставлен в очередь доставки.",
            buttons=(("История запросов", "/history"),),
            transient=True,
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
            transient=True,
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
        latest_lesson = max(
            (
                item
                for item in state.jobs.values()
                if item.action == AgentAction.BUILD_LESSON and item.published_to == pupil.id
            ),
            key=lambda item: item.delivered_at or item.created_at,
            default=None,
        )
        enqueue(
            state,
            teacher,
            AgentAction.SUMMARIZE_LESSON,
            student_id=pupil.id,
            parent_id=latest_lesson.id if latest_lesson else "",
            work="" if uploads else text,
            uploads=uploads,
            student_context=pupil.compact,
        )
        del state.sessions[str(teacher)]

    @staticmethod
    def _set_lesson_topic(session: Session, topic: str) -> None:
        topic = topic.strip()
        if not 1 <= len(topic) <= 200:
            raise ValueError("topic")
        session.values["topic"] = topic
        if part := full_exam_part(topic):
            session.values.update(part=str(part), lesson=str(len(exam_numbers(part))), homework="0")

    def _apply_lesson_intent(
        self,
        state: Workspace,
        session: Session,
        intent: TeacherIntent,
        topic_resolution: LessonTopicResolution | None = None,
    ) -> None:
        values = session.values
        if intent.pupil:
            values["natural"] = "1"
            values["pupil_query"] = intent.pupil
            pupil = resolve_lesson_pupil(state, intent.pupil)
            if pupil:
                values["pupil"] = pupil.id
            else:
                values.pop("pupil", None)
        if intent.exam_part is not None:
            if values.get("part") != str(intent.exam_part):
                values.pop("matched_topics", None)
            values["part"] = str(intent.exam_part)
        for key in ("varied", "prefer_harder"):
            if (preference := getattr(intent, key)) is not None:
                values[key] = "1" if preference else "0"
        for key, count in (("lesson", intent.lesson_count), ("homework", intent.homework_count)):
            if count is not None:
                values[key] = str(count)
        topic = "; ".join(intent.topics)
        if topic_resolution is not None:
            self._apply_topic_resolution(session, topic_resolution)
        elif topic:
            values.pop("topic_label", None)
            self._set_lesson_topic(session, topic)
        elif (
            intent.exam_part is not None
            and "topic" not in values
            and not isinstance(self.topics, TopicMenu)
        ):
            self._set_lesson_topic(session, EXAM_PART_TITLES[intent.exam_part])
        elif "topic" in values and full_exam_part(values["topic"]):
            self._set_lesson_topic(session, values["topic"])

    def _apply_topic_resolution(self, session: Session, resolution: LessonTopicResolution) -> None:
        values = session.values
        matched = json.loads(values.pop("matched_topics", "{}"))
        matched.update(resolution.matched)
        for key in ("topic_label", "topic_missing", "topic_options", "option_token"):
            values.pop(key, None)
        if resolution.unresolved:
            values.pop("topic", None)
            values.pop("catalog_topic", None)
            values["matched_topics"] = json.dumps(matched, ensure_ascii=False)
            values["topic_missing"] = "; ".join(resolution.unresolved)
            if resolution.suggestions:
                values["topic_options"] = json.dumps(
                    list(resolution.suggestions.items())[:5], ensure_ascii=False
                )
                values["option_token"] = new_id()
        else:
            if len(matched) > 1 and any(full_exam_part(code) for code in matched):
                values.pop("topic", None)
                values.pop("catalog_topic", None)
                values["topic_missing"] = "; ".join(matched.values())
                return
            self._set_lesson_topic(session, "; ".join(matched))
            values["topic_label"] = "; ".join(matched.values())
            values["catalog_topic"] = "1"

    @staticmethod
    def _lesson_request(session: Session) -> ToolRequest:
        values = session.values
        topic = values["topic"]
        part = int(values["part"]) if "part" in values else None
        broad = is_broad_topic(topic)
        full = full_exam_part(topic) is not None
        return ToolRequest.model_validate(
            {
                "request_id": "preview",
                "topic": topic,
                "topic_label": values.get("topic_label", ""),
                "exam_part": part,
                "varied": not full and values.get("varied", "1" if broad else "0") == "1",
                "prefer_harder": (
                    not full
                    and part != 1
                    and values.get("prefer_harder", "1" if broad else "0") == "1"
                ),
                "lesson_count": int(values["lesson"]),
                "homework_count": int(values["homework"]),
            }
        )

    def _lesson_preview(
        self, state: Workspace, user: int, session: Session, *, pupil_page: int = 0
    ) -> None:
        values = session.values
        missing = lesson_missing(session)
        title = values.get("topic_label", values.get("topic", ""))
        questions = []
        buttons: tuple[tuple[str, str], ...] = ()
        if "topics" in missing:
            if topic_missing := values.get("topic_missing"):
                questions.append(
                    f"Не удалось однозначно подобрать тему «{topic_missing}» "
                    "в доступной части банка. Уточните название или выберите тему."
                )
            else:
                questions.append("Укажите тему занятия.")
            buttons = (("Темы", "/topics"),)
            if topic_options := values.get("topic_options"):
                token = values["option_token"]
                buttons = (
                    tuple(
                        (label, f"/topic_option {token} {index}")
                        for index, (_, label) in enumerate(json.loads(topic_options))
                    )
                    + buttons
                )
            if "part" in values:
                buttons += (("Искать по всем частям ЕГЭ", "/topic_any_part"),)
        if "pupil" in missing:
            if values.get("pupil_query"):
                questions.append(
                    f"По имени «{values['pupil_query']}» не удалось однозначно выбрать ученика."
                )
            if state.students:
                questions.append("Выберите ученика.")
                buttons += pupil_buttons(
                    list(state.students.values()), "/lesson_pupil", "/lesson_pupils", pupil_page
                )
            else:
                questions.append("Сначала добавьте ученика.")
                buttons += (("Добавить ученика", "/student"),)
        if "lesson_count" in missing and "homework_count" in missing:
            questions.append(
                "Сколько задач нужно на занятие (1–30) и на ДЗ (0–20)? "
                "Можно ответить двумя числами через пробел."
            )
        elif "lesson_count" in missing:
            questions.append("Сколько задач нужно на занятие (1–30)?")
        elif "homework_count" in missing:
            questions.append("Сколько задач нужно на ДЗ (0–20)?")
        if missing:
            if "topics" in missing:
                session.step = "lesson_topic"
            elif "pupil" in missing:
                session.step = "lesson_pupil"
            else:
                session.step = "lesson_counts"
            if title and not values.get("natural"):
                questions.insert(0, f"Тема: {title}.")
            notice(state, user, "\n".join(questions), buttons=buttons, transient=True)
            return

        request = self._lesson_request(session)
        session.step = "lesson_confirm"
        pupil = state.students.get(values.get("pupil", ""))
        audience = f"Ученик: {pupil.name}.\n" if pupil else ""
        part = (
            f"Часть ЕГЭ: {request.exam_part}.\n"
            if request.exam_part and not full_exam_part(request.topic)
            else ""
        )
        confirmation = " Можно ответить «да»." if values.get("natural") else ""
        preferences = ""
        if request.varied:
            preferences += "Разнообразный подбор задач. "
        if request.prefer_harder:
            preferences += "Приоритет более сложным задачам. "
        notice(
            state,
            user,
            f"{audience}Тема: {title}.\n{part}Задач на занятие: {request.lesson_count}. "
            f"Задач на ДЗ: {request.homework_count}.\n{preferences}Подтвердите параметры занятия."
            + confirmation,
            buttons=(("Подтвердить", "/confirm"),),
            transient=True,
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
        if session.step == "context_note":
            pupil = state.students[values["pupil"]]
            note = text.strip()
            compact = "\n".join(filter(None, (pupil.compact, note)))
            if uploads or not note or len(compact) > 6000:
                notice(
                    state,
                    user,
                    "Пришлите заметку текстом. Весь краткий профиль вмещает до 6000 символов.",
                    transient=True,
                )
                return
            stamp = datetime.now(UTC).isoformat(timespec="seconds")
            pupil.journal.append(f"Контекст · {stamp}\n{note}")
            pupil.compact = compact
            del state.sessions[str(user)]
            notice(
                state,
                user,
                f"Контекст ученика «{pupil.name}» сохранён.",
                buttons=(
                    ("Посмотреть контекст", f"/context {pupil.id}"),
                    ("К карточке ученика", f"/pupil {pupil.id}"),
                ),
                transient=True,
            )
        elif session.step == "student_name":
            if not 1 <= len(text.strip()) <= 100:
                raise ValueError("name")
            values["name"], session.step = text.strip(), "student_username"
            notice(
                state,
                user,
                "Введи Telegram @username ученика или пропусти этот шаг.",
                buttons=(("Пропустить", "/skip_username"),),
                transient=True,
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
            if isinstance(self.topics, TopicMenu):
                topics = tuple(topic.strip() for topic in text.split(";") if topic.strip())
                if uploads or not topics or len(text.strip()) > 200:
                    raise ValueError("topic")
                part = int(values["part"]) if "part" in values else None
                resolution = await resolve_lesson_topics(self.topics, topics, (), part, None)
                self._apply_topic_resolution(session, resolution)
            else:
                self._set_lesson_topic(session, text)
            self._lesson_preview(state, user, session)
        elif session.step == "lesson_pupil":
            self._apply_lesson_intent(state, session, TeacherIntent(action="lesson", pupil=text))
            self._lesson_preview(state, user, session)
        elif session.step == "lesson_counts":
            counts = text.split()
            fields = [key for key in ("lesson", "homework") if key not in values]
            if len(counts) != len(fields):
                raise ValueError("counts")
            values.update(zip(fields, counts, strict=True))
            self._lesson_preview(state, user, session)
        elif (
            session.step == "lesson_confirm"
            and not uploads
            and (
                text == "/confirm"
                or values.get("natural")
                and text.strip().casefold().rstrip(".!") in {"да", "подтверждаю"}
            )
        ):
            request = self._lesson_request(session)
            if isinstance(self.topics, TopicMenu) and not values.get("catalog_topic"):
                topics = tuple(topic.strip() for topic in request.topic.split(";") if topic.strip())
                resolution = await resolve_lesson_topics(
                    self.topics, topics, (), request.exam_part, None
                )
                self._apply_topic_resolution(session, resolution)
                self._lesson_preview(state, user, session)
                return
            enqueue(
                state,
                user,
                AgentAction.BUILD_LESSON,
                student_id=values.get("pupil", ""),
                topic=request.topic,
                topic_label=request.topic_label,
                exam_part=request.exam_part,
                varied=request.varied,
                prefer_harder=request.prefer_harder,
                lesson_count=request.lesson_count,
                homework_count=request.homework_count,
            )
            del state.sessions[str(user)]
        elif session.step in ("summary_input", "summary_upload"):
            if uploads and not is_transcript_attachment(uploads):
                notice(
                    state,
                    user,
                    "Пришлите один файл TXT, SRT или VTT либо вставьте расшифровку текстом.",
                    transient=True,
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
                    transient=True,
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
                notice(state, teacher, f"{job_label(state, job)}. Работа поступила на проверку.")
                notice(
                    state,
                    user,
                    "Работа принята на проверку.",
                    buttons=(("Статус", "/status"), ("Мои материалы", "/assignments")),
                    transient=True,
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
                transient=True,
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
                transient=True,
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
                transient=True,
            )
        else:
            notice(state, user, "Завершите текущий шаг или отмените ввод.")
