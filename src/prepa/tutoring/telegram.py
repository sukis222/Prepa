"""Thin aiogram transport for both roles. All authority is checked by the orchestrator."""

import asyncio
import base64
import logging
import os
import re
from contextlib import suppress
from io import BytesIO
from pathlib import Path

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Message,
)

from prepa.agents.hint_coach import HintCoach
from prepa.agents.homework_checker import HomeworkChecker
from prepa.bot.settings import Settings
from prepa.llm import ModelRegistry, Role
from prepa.llm.images import MAX_IMAGE_BYTES
from prepa.llm.speech import transcribe_audio
from prepa.schemas.tutoring import ToolRequest, ToolResult, Upload
from prepa.tutoring.assessment import AssessmentBuilder
from prepa.tutoring.catalog import BankDocuments, LessonBuilder, LocalCatalog
from prepa.tutoring.hints import HintTool
from prepa.tutoring.homework import HomeworkTool, exam_lines, homework_topics
from prepa.tutoring.orchestrator import STUDENT_MENU, TEACHER_MENU, Orchestrator
from prepa.tutoring.repository import PostgresWorkflow
from prepa.tutoring.state import Notice
from prepa.tutoring.summary import TutorSummarizer, is_transcript_attachment
from prepa.tutoring.tools import build_router
from prepa.tutoring.topics import TopicMenu
from prepa.tutoring.worker import Worker

logger = logging.getLogger(__name__)


def notice_keyboard(item: Notice, native_menu: bool) -> InlineKeyboardMarkup | None:
    buttons = tuple((label, command) for label, command in item.buttons if command != "/help")
    if native_menu and buttons in (TEACHER_MENU, STUDENT_MENU):
        buttons = ()
    return (
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=label, callback_data=command)]
                for label, command in buttons
            ]
        )
        if buttons
        else None
    )


async def edit_notice(
    bot: Bot, item: Notice, message_id: int, *, native_menu: bool = False
) -> bool:
    if not item.text or len(item.text) > 2000:
        return False
    try:
        await bot.edit_message_text(
            chat_id=item.recipient,
            message_id=message_id,
            text=item.text,
            reply_markup=notice_keyboard(item, native_menu),
        )
    except TelegramBadRequest as exc:
        return "message is not modified" in exc.message.lower()
    return True


async def deliver(bot: Bot, item: Notice, *, native_menu: bool = False) -> tuple[int, ...]:
    keyboard = notice_keyboard(item, native_menu)
    keyboard_on_file = bool(
        item.files and any(cmd.startswith("/choose ") for _, cmd in item.buttons)
    )
    transient_ids = []
    for offset in range(0, len(item.text), 2000):
        message = await bot.send_message(
            item.recipient,
            item.text[offset : offset + 2000],
            reply_markup=keyboard
            if not keyboard_on_file and offset + 2000 >= len(item.text)
            else None,
        )
        if item.transient:
            transient_ids.append(message.message_id)
    for index, file in enumerate(item.files, 1):
        await bot.send_document(
            item.recipient,
            BufferedInputFile(
                base64.b64decode(file.content_base64, validate=True), filename=file.name
            ),
            reply_markup=keyboard if keyboard_on_file and index == len(item.files) else None,
        )
    for upload in item.uploads:
        if upload.kind == "photo":
            await bot.send_photo(item.recipient, upload.file_id)
        elif upload.kind == "audio":
            await bot.send_audio(item.recipient, upload.file_id)
        elif upload.kind == "voice":
            await bot.send_voice(item.recipient, upload.file_id)
        else:
            await bot.send_document(item.recipient, upload.file_id)
    return tuple(transient_ids)


async def delete_message(bot: Bot, chat_id: int, message_id: int) -> None:
    with suppress(TelegramAPIError):
        await bot.delete_message(chat_id, message_id)


def menu_commands(menu: tuple[tuple[str, str], ...]) -> list[BotCommand]:
    return [
        BotCommand(command=command.removeprefix("/"), description=label) for label, command in menu
    ]


async def voice_request(bot: Bot, upload: Upload, api_key: str) -> str:
    file = await bot.get_file(upload.file_id)
    if not file.file_path or file.file_size is None or file.file_size > 20_000_000:
        raise ValueError("Recording cannot be downloaded")
    buffer = BytesIO()
    await bot.download_file(file.file_path, destination=buffer)
    path = Path(file.file_path)
    if path.suffix.lower() == ".oga":
        path = path.with_suffix(".ogg")
    return await transcribe_audio(api_key, path.name, buffer.getvalue())


def create_router(service: Orchestrator, *, bot: Bot | None = None, speech_key: str = "") -> Router:
    router = Router(name="tutoring")
    teacher_menus: set[int] = set()

    @router.message()
    async def message_handler(message: Message) -> None:
        if message.chat.type != "private" or message.from_user is None:
            await message.answer("Работа доступна только в личном чате с ботом.")
            return
        uploads: tuple[Upload, ...] = ()
        text = message.text or message.caption or ""
        if message.photo:
            uploads = (Upload(kind="photo", file_id=message.photo[-1].file_id),)
        elif message.document:
            uploads = (
                Upload(
                    kind="document",
                    file_id=message.document.file_id,
                    name=(message.document.file_name or "document")[:150],
                ),
            )
        elif message.audio:
            uploads = (Upload(kind="audio", file_id=message.audio.file_id),)
        elif message.voice:
            uploads = (Upload(kind="voice", file_id=message.voice.file_id),)
        if not text and not uploads:
            await message.answer("Пришлите текст, фото, документ или запись занятия.")
            return
        try:
            event_kind = "message"
            if bot:
                user = message.from_user.id
                teacher = await service.repository.resolve(user) is None and (
                    await service.is_teacher(user)
                )
                if teacher and user not in teacher_menus:
                    with suppress(TelegramAPIError):
                        await bot.set_my_commands(
                            menu_commands(TEACHER_MENU), scope=BotCommandScopeChat(chat_id=user)
                        )
                        teacher_menus.add(user)
                if teacher and uploads and uploads[0].kind in ("audio", "voice"):
                    async with service.repository.transaction(user) as unit:
                        session = unit.state.sessions.get(str(user))
                    if session is None or session.step.startswith("lesson_"):
                        if not speech_key or not service.llm:
                            await message.answer(
                                "Голосовые запросы недоступны. Напишите запрос текстом."
                            )
                            return
                        try:
                            text = await voice_request(bot, uploads[0], speech_key)
                            if text.startswith("/"):
                                raise ValueError("Transcription must be a plain-text request")
                        except Exception:
                            await message.answer(
                                "Не удалось распознать запись. "
                                "Пришлите короткое голосовое или текст."
                            )
                            return
                        uploads = ()
                        event_kind = "voice"
            response = await service.handle(
                message.from_user.id,
                text,
                event_id=f"{event_kind}:{message.chat.id}:{message.message_id}",
                username=message.from_user.username or "",
                uploads=uploads,
            )
        except Exception:
            logger.warning("Tutoring message failed")
            await message.answer("Запрос не обработан. Повторите позже; /help — команды.")
            return
        if response:
            await message.answer(response)

    @router.callback_query()
    async def callback_handler(callback: CallbackQuery) -> None:
        if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
            await callback.answer("Откройте личный чат с ботом.")
            return
        await callback.answer()
        try:
            response = await service.handle(
                callback.from_user.id,
                callback.data or "/help",
                event_id="callback:" + callback.id,
                username=callback.from_user.username or "",
            )
        except Exception:
            response = "Не удалось выполнить действие. Повторите позже."
        if response:
            await callback.message.answer(response)

    return router


async def summarize_transcript(
    bot: Bot, summarizer: TutorSummarizer, request: ToolRequest
) -> ToolResult:
    if not request.uploads:
        return await summarizer(request)
    if not is_transcript_attachment(request.uploads):
        return ToolResult(text="Пришлите готовую расшифровку текстом или одним файлом TXT/SRT/VTT.")
    upload = request.uploads[0]
    file = await bot.get_file(upload.file_id)
    if not file.file_path or file.file_size is None or file.file_size > 400003:
        return ToolResult(text="Пришлите расшифровку в UTF-8 длиной до 100000 символов.")
    # Only an authorized summary job reaches this download. A Telegram caption is
    # a label for the file and must not become part of the student's transcript.
    buffer = BytesIO()
    await bot.download_file(file.file_path, destination=buffer)
    try:
        text = buffer.getvalue().decode("utf-8-sig")
    except UnicodeDecodeError:
        return ToolResult(text="Сохраните текст расшифровки в кодировке UTF-8 и повторите.")
    if len(text) > 100000 or "\x00" in text:
        return ToolResult(text="Нужен текстовый файл длиной до 100000 символов.")
    parsed = ToolRequest.model_validate({**request.model_dump(), "work": text, "uploads": ()})
    return await summarizer(parsed)


async def fetch_upload(bot: Bot, upload: Upload) -> bytes | None:
    """Download one attachment of an authorized homework job.

    None when it is too large or Telegram no longer serves it: the checker skips it.
    """
    try:
        file = await bot.get_file(upload.file_id)
        if not file.file_path or file.file_size is None or file.file_size > MAX_IMAGE_BYTES:
            return None
        buffer = BytesIO()
        await bot.download_file(file.file_path, destination=buffer)
    except TelegramAPIError:
        return None
    return buffer.getvalue()


def positive(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip() or str(default)
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"{name}: целое число больше нуля")
    return int(raw)


async def run(settings: Settings) -> None:
    root = await asyncio.to_thread(Path(os.environ.get("KNOWLEDGE_ROOT", ".")).resolve)
    catalog = LocalCatalog(root)
    topics = await asyncio.to_thread(TopicMenu.from_catalog, catalog)
    repository = PostgresWorkflow(settings.database_url)
    task_topics = await asyncio.to_thread(homework_topics, catalog)
    router_mode = os.environ.get("TUTORING_ROUTER", "auto")
    access_code = os.environ.get("TEACHER_ACCESS_CODE", "").strip()
    if access_code and not re.fullmatch(r"[A-Za-z0-9_-]{8,50}", access_code):
        raise ValueError("TEACHER_ACCESS_CODE: 8–50 символов A-Z, a-z, 0-9, _ или -")
    async with Bot(settings.token) as bot, ModelRegistry() as models:
        llm = None
        if router_mode in ("auto", "llm"):
            try:
                llm = models.get(Role.TUTORING_ROUTER)
            except ValueError:
                if router_mode == "llm":
                    raise
                logger.info("Tutoring router model is unavailable; using bot commands")
        summary_llm = models.get(Role.TUTORING_SUMMARY)
        account = await bot.get_me()
        service = Orchestrator(
            repository,
            settings.teacher_ids,
            account.username or "",
            topics,
            llm,
            hint_limit=positive("HINT_DAILY_LIMIT", 10),
            task_topics=task_topics,
            access_code=access_code,
        )
        documents = BankDocuments(root, engine=os.environ.get("LATEX_ENGINE", "xelatex"))
        summarizer = TutorSummarizer(summary_llm)

        async def summary_job(request: ToolRequest) -> ToolResult:
            return await summarize_transcript(bot, summarizer, request)

        checker_llm = models.get(Role.HOMEWORK_CHECK)
        homework = HomeworkTool(
            HomeworkChecker(checker_llm) if checker_llm else None,
            lambda upload: fetch_upload(bot, upload),
            await asyncio.to_thread(exam_lines, root),
            task_topics,
        )
        hint_llm = models.get(Role.HINT)
        coach = HintTool(HintCoach(hint_llm) if hint_llm else None, positive("HINT_TASK_LIMIT", 3))
        tools = build_router(
            LessonBuilder(catalog, documents),
            checker=homework,
            coach=coach,
            examiner=AssessmentBuilder(catalog, documents),
            summarizer=summary_job,
        )
        worker = Worker(
            repository,
            tools,
            lambda item: deliver(bot, item, native_menu=True),
            # Teachers who joined by code are not in the allowlist; every workspace owner
            # is a teacher then (workspaces exist only for allowed or code-granted accounts).
            None if access_code else settings.teacher_ids,
            delete_message=lambda chat_id, message_id: delete_message(bot, chat_id, message_id),
            edit_notice=lambda item, message_id: edit_notice(
                bot, item, message_id, native_menu=True
            ),
        )
        dispatcher = Dispatcher()
        await bot.set_my_commands(menu_commands(STUDENT_MENU))
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        dispatcher.include_router(
            create_router(service, bot=bot, speech_key=os.environ.get("OPENAI_API_KEY", "").strip())
        )
        jobs, outbox = (
            asyncio.create_task(worker.run_jobs()),
            asyncio.create_task(worker.run_outbox()),
        )
        try:
            await dispatcher.start_polling(
                bot,
                allowed_updates=["message", "callback_query"],
                handle_as_tasks=False,
                close_bot_session=False,
            )
        finally:
            for task in (jobs, outbox):
                task.cancel()
            for task in (jobs, outbox):
                with suppress(asyncio.CancelledError):
                    await task
