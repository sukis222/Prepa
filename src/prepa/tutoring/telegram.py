"""Thin aiogram transport for both roles. All authority is checked by the orchestrator."""

import asyncio
import base64
import logging
import os
from contextlib import AsyncExitStack, suppress
from io import BytesIO
from pathlib import Path

from aiogram import Bot, Dispatcher, Router
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from prepa.bot.settings import Settings
from prepa.llm import OpenRouterLLM, OpenRouterSettings
from prepa.llm.openrouter import TutoringSummarySettings
from prepa.schemas.tutoring import ToolRequest, ToolResult, Upload
from prepa.tutoring.assessment import AssessmentBuilder
from prepa.tutoring.catalog import BankDocuments, LessonBuilder, LocalCatalog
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


async def run(settings: Settings) -> None:
    root = await asyncio.to_thread(Path(os.environ.get("KNOWLEDGE_ROOT", ".")).resolve)
    catalog = LocalCatalog(root)
    topics = "Темы ручной базы (можно вводить код):\n" + "\n".join(
        dict.fromkeys(title for title, _ in catalog.topics())
    )
    repository = PostgresWorkflow(settings.database_url)
    classify_intent = os.environ.get("TUTORING_ROUTER") == "llm"
    model_summary = os.environ.get("TUTORING_SUMMARIZER", "local") == "openrouter"
    dedicated_summary = model_summary and bool(
        os.environ.get("TUTORING_SUMMARIZER_MODEL", "").strip()
    )
    async with Bot(settings.token) as bot, AsyncExitStack() as cleanup:
        llm = None
        if classify_intent or (model_summary and not dedicated_summary):
            llm = OpenRouterLLM(OpenRouterSettings.from_env())
            cleanup.push_async_callback(llm.aclose)
        summary_llm = llm if model_summary else None
        if dedicated_summary:
            try:
                summary_config = TutoringSummarySettings.from_env()
            except ValueError:
                logger.warning(
                    "Invalid dedicated summary configuration; using local quote selection"
                )
                summary_llm = None
            else:
                summary_llm = OpenRouterLLM(summary_config)
                cleanup.push_async_callback(summary_llm.aclose)
        account = await bot.get_me()
        service = Orchestrator(
            repository,
            settings.teacher_ids,
            account.username or "",
            topics,
            llm if classify_intent else None,
        )
        documents = BankDocuments(root, engine=os.environ.get("LATEX_ENGINE", "xelatex"))
        summarizer = TutorSummarizer(summary_llm)

        async def summary_job(request: ToolRequest) -> ToolResult:
            return await summarize_transcript(bot, summarizer, request)

        tools = build_router(
            LessonBuilder(catalog, documents),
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
