"""Thin aiogram transport for both roles. All authority is checked by the orchestrator."""

import asyncio
import base64
import logging
import os
from contextlib import suppress
from io import BytesIO
from pathlib import Path

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from prepa.agents.hint_coach import HintCoach
from prepa.agents.homework_checker import HomeworkChecker
from prepa.bot.settings import Settings
from prepa.llm import ModelRegistry, Role
from prepa.llm.images import MAX_IMAGE_BYTES
from prepa.schemas.tutoring import ToolRequest, ToolResult, Upload
from prepa.tutoring.assessment import AssessmentBuilder
from prepa.tutoring.catalog import BankDocuments, LessonBuilder, LocalCatalog
from prepa.tutoring.hints import HintTool
from prepa.tutoring.homework import HomeworkTool, exam_lines
from prepa.tutoring.orchestrator import Orchestrator
from prepa.tutoring.repository import PostgresWorkflow
from prepa.tutoring.state import Notice
from prepa.tutoring.summary import TutorSummarizer
from prepa.tutoring.tools import build_router
from prepa.tutoring.worker import Worker

logger = logging.getLogger(__name__)


async def deliver(bot: Bot, item: Notice) -> None:
    keyboard = (
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=label, callback_data=command)]
                for label, command in item.buttons
            ]
        )
        if item.buttons
        else None
    )
    for offset in range(0, len(item.text), 2000):
        await bot.send_message(
            item.recipient,
            item.text[offset : offset + 2000],
            reply_markup=keyboard if offset + 2000 >= len(item.text) else None,
        )
    for file in item.files:
        await bot.send_document(
            item.recipient,
            BufferedInputFile(
                base64.b64decode(file.content_base64, validate=True), filename=file.name
            ),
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


def create_router(service: Orchestrator) -> Router:
    router = Router(name="tutoring")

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
            response = await service.handle(
                message.from_user.id,
                text,
                event_id=f"message:{message.chat.id}:{message.message_id}",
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
    upload = request.uploads[0]
    if (
        len(request.uploads) != 1
        or upload.kind != "document"
        or Path(upload.name).suffix.casefold() not in {".txt", ".srt", ".vtt"}
    ):
        return ToolResult(text="Пришлите готовую расшифровку текстом или одним файлом TXT/SRT/VTT.")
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
    topics = "Темы ручной базы (можно вводить код):\n" + "\n".join(
        dict.fromkeys(title for title, _ in catalog.topics())
    )
    repository = PostgresWorkflow(settings.database_url)
    classify_intent = os.environ.get("TUTORING_ROUTER") == "llm"
    async with Bot(settings.token) as bot, ModelRegistry() as models:
        llm = models.get(Role.TUTORING_ROUTER) if classify_intent else None
        summary_llm = models.get(Role.TUTORING_SUMMARY)
        account = await bot.get_me()
        service = Orchestrator(
            repository,
            settings.teacher_ids,
            account.username or "",
            topics,
            llm,
            hint_limit=positive("HINT_DAILY_LIMIT", 10),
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
        worker = Worker(repository, tools, lambda item: deliver(bot, item), settings.teacher_ids)
        dispatcher = Dispatcher()
        dispatcher.include_router(create_router(service))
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
