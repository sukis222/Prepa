"""Exercise aiogram adapter, startup and durable repository SQL boundary offline."""

import asyncio
import base64
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import Chat, Message
from test_tutoring import MemoryRepository

from prepa.agents.orchestrator.router import AgentAction
from prepa.llm import roles
from prepa.schemas.tutoring import StoredFile, ToolRequest, Upload
from prepa.tutoring import telegram
from prepa.tutoring.orchestrator import Orchestrator, notice
from prepa.tutoring.repository import PostgresWorkflow
from prepa.tutoring.state import Notice, Session
from prepa.tutoring.worker import Worker


def message(**changes):
    values = dict(
        text="/start",
        caption=None,
        chat=SimpleNamespace(type="private", id=1),
        from_user=SimpleNamespace(id=1, username="teacher"),
        photo=None,
        document=None,
        audio=None,
        voice=None,
        message_id=4,
        answer=AsyncMock(),
    )
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.mark.parametrize("kind", ["text", "photo", "document", "audio", "voice", "none", "group"])
def test_message_transport(kind):
    service = SimpleNamespace(handle=AsyncMock(return_value="reply"))
    router = telegram.create_router(service)
    incoming = message()
    if kind in ("photo", "document", "audio", "voice"):
        incoming.text = None
        payload = SimpleNamespace(file_id="file", file_name="work.pdf")
        setattr(incoming, kind, [payload] if kind == "photo" else payload)
    if kind == "none":
        incoming.text = None
    if kind == "group":
        incoming.chat.type = "group"
    asyncio.run(router.message.handlers[0].callback(incoming))
    if kind in ("none", "group"):
        service.handle.assert_not_awaited()
    else:
        service.handle.assert_awaited_once()
        assert incoming.answer.call_args.args == ("reply",)


def test_errors_and_callbacks():
    async def scenario():
        service = SimpleNamespace(handle=AsyncMock(side_effect=ValueError("secret")))
        router = telegram.create_router(service)
        incoming = message()
        await router.message.handlers[0].callback(incoming)
        assert "secret" not in incoming.answer.call_args.args[0]
        service.handle.side_effect = None
        service.handle.return_value = None
        await router.message.handlers[0].callback(incoming)
        invalid = SimpleNamespace(message=None, answer=AsyncMock())
        await router.callback_query.handlers[0].callback(invalid)
        valid = SimpleNamespace(
            message=Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=1, type="private")),
            answer=AsyncMock(),
            from_user=SimpleNamespace(id=1, username="u"),
            data="/confirm",
            id="callback",
        )
        await router.callback_query.handlers[0].callback(valid)
        assert service.handle.call_args.kwargs["event_id"] == "callback:callback"

    asyncio.run(scenario())


def test_teacher_voice_is_forwarded_as_text(monkeypatch):
    repo = MemoryRepository()
    service = Orchestrator(repo, frozenset({1}), "test_bot", "topics", AsyncMock())
    handle = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "handle", handle)
    transcribe = AsyncMock(return_value="Дай шесть задач по оптике")
    monkeypatch.setattr(telegram, "voice_request", transcribe)
    bot = AsyncMock()
    router = telegram.create_router(service, bot=bot, speech_key="fixture")
    incoming = message(text=None, voice=SimpleNamespace(file_id="voice"))
    asyncio.run(router.message.handlers[0].callback(incoming))
    assert handle.await_args.args == (1, "Дай шесть задач по оптике")
    assert handle.await_args.kwargs["uploads"] == ()
    assert handle.await_args.kwargs["event_id"] == "voice:1:4"
    assert bot.set_my_commands.await_args.args[0][0].command == "lesson"


def test_delivery_projects_media_and_keyboard():
    bot = SimpleNamespace(
        **{
            name: AsyncMock()
            for name in ("send_message", "send_document", "send_photo", "send_audio", "send_voice")
        }
    )
    item = Notice(
        id="a",
        recipient=1,
        text="long" * 1001,
        buttons=(("OK", "/confirm"), ("Меню", "/help")),
        files=(StoredFile(name="test.pdf", content_base64=base64.b64encode(b"pdf").decode()),),
        uploads=tuple(Upload(kind=k, file_id=k) for k in ("photo", "document", "audio", "voice")),
    )
    asyncio.run(telegram.deliver(bot, item))
    assert bot.send_message.await_count == 3
    assert len(bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard) == 1
    assert (
        bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        == "/confirm"
    )
    assert bot.send_document.await_count == 2
    for name in ("send_photo", "send_audio", "send_voice"):
        getattr(bot, name).assert_awaited_once()
    asyncio.run(telegram.deliver(bot, Notice(id="b", recipient=1, text="simple")))
    asyncio.run(
        telegram.deliver(
            bot,
            Notice(
                id="c",
                recipient=1,
                text="Готово",
                buttons=(("Отправить ученику", "/choose job"),),
                files=item.files * 2,
            ),
        )
    )
    assert bot.send_message.call_args.kwargs["reply_markup"] is None
    before_last, last = bot.send_document.call_args_list[-2:]
    assert before_last.kwargs["reply_markup"] is None
    assert last.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "/choose job"


def test_chat_cleanup_survives_worker_restart_and_preserves_results():
    async def scenario():
        repo = MemoryRepository()
        service = Orchestrator(repo, frozenset({1}), "test_bot", "topics")
        deliver = AsyncMock(side_effect=[(101,), (), (102,), ()])
        delete = AsyncMock()
        worker = Worker(repo, AsyncMock(), deliver, delete_message=delete)

        await service.handle(1, "/student", event_id="message:1:10")
        assert await worker.flush(1)
        delete.assert_awaited_once_with(1, 10)
        worker = Worker(repo, AsyncMock(), deliver, delete_message=delete)
        async with repo.transaction(1) as unit:
            notice(unit.state, 1, "Результат другой задачи")
        assert await worker.flush(1)
        assert delete.await_count == 1

        await service.handle(1, "Вася", event_id="message:1:11")
        assert await worker.flush(1)
        assert [call.args for call in delete.await_args_list] == [(1, 10), (1, 11), (1, 101)]
        async with repo.transaction(1) as unit:
            unit.state.sessions["1"] = Session(step="summary_input")
            notice(
                unit.state,
                1,
                "PDF",
                files=(StoredFile(name="result.pdf", content_base64="cGRm"),),
                transient=True,
            )
            unit.state.sessions.pop("1")
        assert await worker.flush(1)
        assert delete.await_args.args == (1, 102)
        assert not deliver.await_args.args[0].transient
        assert not repo.read().transient_messages

    asyncio.run(scenario())


def test_transient_steps_reuse_message_and_leave_files_separate():
    async def scenario():
        repo = MemoryRepository()
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=101)
        worker = Worker(
            repo,
            AsyncMock(),
            lambda item: telegram.deliver(bot, item),
            edit_notice=lambda item, message_id: telegram.edit_notice(bot, item, message_id),
        )

        async def send(text, **kwargs):
            async with repo.transaction(1) as unit:
                notice(unit.state, 1, text, transient=True, **kwargs)
            assert await worker.flush(1)

        await send("Выберите ученика")
        await send("Пришлите решение", buttons=(("Подтвердить", "/done"),))
        assert bot.send_message.await_count == 1
        edited = bot.edit_message_text.await_args.kwargs
        assert edited["message_id"] == 101 and edited["text"] == "Пришлите решение"
        assert edited["reply_markup"].inline_keyboard[0][0].callback_data == "/done"

        method = EditMessageText(chat_id=1, message_id=101, text="Проверка")
        bot.edit_message_text.side_effect = TelegramBadRequest(method, "message is not modified")
        await send("Пришлите решение", buttons=(("Подтвердить", "/done"),))
        assert bot.send_message.await_count == 1

        bot.edit_message_text.side_effect = TelegramBadRequest(method, "message to edit not found")
        bot.send_message.return_value = SimpleNamespace(message_id=102)
        await send("Работа принята на проверку.")
        assert repo.read().transient_messages == {1: [102]}
        await send("PDF", files=(StoredFile(name="result.pdf", content_base64="cGRm"),))
        assert bot.edit_message_text.await_count == 3
        bot.send_document.assert_awaited_once()
        bot.delete_message.assert_not_awaited()

    asyncio.run(scenario())


def test_pg_transaction_and_lookups(monkeypatch):
    async def scenario():
        cursor = SimpleNamespace(
            fetchone=AsyncMock(return_value=({},)),
            fetchall=AsyncMock(return_value=[(1,), (2,)]),
            rowcount=1,
        )
        conn = SimpleNamespace(execute=AsyncMock(return_value=cursor))
        manager = AsyncMock()
        manager.__aenter__.return_value = conn
        monkeypatch.setattr(
            "prepa.tutoring.repository.AsyncConnection.connect", AsyncMock(return_value=manager)
        )
        repo = PostgresWorkflow("unused")
        async with repo.transaction(1) as unit:
            await unit.invite("secret-token", "pupil")
            assert await unit.bind(10, "pupil")
            cursor.rowcount = 0
            assert not await unit.bind(11, "pupil")
        calls = conn.execute.call_args_list
        assert any("FOR UPDATE" in call.args[0] for call in calls)
        assert not any("secret-token" in str(call) for call in calls)
        cursor.fetchone.return_value = (1, "pupil")
        assert await repo.resolve(10) == (1, "pupil")
        assert await repo.invitation("token") == (1, "pupil")
        cursor.fetchone.return_value = None
        assert await repo.resolve(99) is None
        assert await repo.invitation("bad") is None
        assert await repo.owners() == [1, 2]
        cursor.fetchone.return_value = ("true",)
        assert await repo.granted(5)
        cursor.fetchone.return_value = None
        assert not await repo.granted(6)

    asyncio.run(scenario())


@pytest.mark.parametrize("router_mode", ["commands", "llm", None, "auto"])
@pytest.mark.parametrize("use_summarizer", [False, True])
@pytest.mark.parametrize("dedicated", ["", "benchmark/confirmed-model", "openrouter/auto"])
def test_startup_shutdown(monkeypatch, router_mode, use_summarizer, dedicated):
    async def scenario():
        bot = AsyncMock()
        bot.get_me.return_value = SimpleNamespace(username="bot")
        manager = AsyncMock()
        manager.__aenter__.return_value = bot
        monkeypatch.setattr(telegram, "Bot", lambda _: manager)
        dispatcher = SimpleNamespace(include_router=MagicMock(), start_polling=AsyncMock())
        monkeypatch.setattr(telegram, "Dispatcher", lambda: dispatcher)
        monkeypatch.setattr(telegram.LocalCatalog, "topics", lambda _: [])
        monkeypatch.setattr(telegram.Worker, "run_jobs", AsyncMock())
        monkeypatch.setattr(telegram.Worker, "run_outbox", AsyncMock())
        create_router = MagicMock(wraps=telegram.create_router)
        worker_factory = MagicMock(wraps=telegram.Worker)
        monkeypatch.setattr(telegram, "create_router", create_router)
        monkeypatch.setattr(telegram, "Worker", worker_factory)
        llm = SimpleNamespace(
            aclose=AsyncMock(), generate=AsyncMock(return_value={"selected": [1]})
        )
        paid = SimpleNamespace(
            aclose=AsyncMock(), generate=AsyncMock(return_value={"selected": [1]})
        )
        monkeypatch.setenv("OPENROUTER_API_KEY", "fixture")
        monkeypatch.delenv("OPENROUTER_MODEL", raising=False)
        monkeypatch.delenv("TUTORING_SUMMARIZER_MODEL", raising=False)
        if dedicated:
            monkeypatch.setenv("TUTORING_SUMMARIZER_MODEL", dedicated)
        llm_factory = MagicMock(
            side_effect=lambda config: (
                paid if isinstance(config, roles.TutoringSummarySettings) else llm
            )
        )
        monkeypatch.setattr(roles, "OpenRouterLLM", llm_factory)
        monkeypatch.delenv("TUTORING_ROUTER_PROVIDER", raising=False)
        monkeypatch.delenv("TUTORING_ROUTER_MODEL", raising=False)
        if router_mode is None:
            monkeypatch.delenv("TUTORING_ROUTER", raising=False)
        else:
            monkeypatch.setenv("TUTORING_ROUTER", router_mode)
        if router_mode == "auto":
            monkeypatch.setenv("TUTORING_ROUTER_PROVIDER", "invalid")
        use_router = router_mode in (None, "llm")
        monkeypatch.delenv("TUTORING_SUMMARIZER", raising=False)
        if use_summarizer:
            monkeypatch.setenv("TUTORING_SUMMARIZER", "openrouter")

        async def submit_summary(*args, **kwargs):
            tools = worker_factory.call_args.args[1]
            response = await tools.dispatch(
                AgentAction.SUMMARIZE_LESSON,
                ToolRequest(request_id="job", work="Ученик: Я путаю единицы давления."),
            )
            assert "«Я путаю единицы давления.»" in response.summary
            assert ("отобранным моделью" in response.text) == (
                use_summarizer and dedicated != "openrouter/auto"
            )

        dispatcher.start_polling.side_effect = submit_summary
        await telegram.run(SimpleNamespace(database_url="unused", token="token", teacher_ids=None))
        dispatcher.start_polling.assert_awaited_once()
        router_llm = create_router.call_args.args[0].llm
        assert (router_llm and router_llm.inner) is (llm if use_router else None)
        assert llm.generate.await_count == int(use_summarizer and not dedicated)
        assert paid.generate.await_count == int(
            use_summarizer and dedicated == "benchmark/confirmed-model"
        )
        assert llm.aclose.await_count == int(use_router or (use_summarizer and not dedicated))
        assert paid.aclose.await_count == int(
            use_summarizer and dedicated == "benchmark/confirmed-model"
        )
        assert llm_factory.call_count == paid.aclose.await_count + llm.aclose.await_count

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("lesson.TXT", "Ученик: Я путаю единицы давления."),
        ("zoom.srt", "1\r\n00:00:00,000 --> 00:00:02,000\r\nУченик: Я путаю единицы давления."),
        (
            "zoom.vtt",
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n<v Ученик>Я путаю единицы давления.",
        ),
    ],
    ids=["txt", "srt", "vtt"],
)
def test_transcript_file_is_the_only_source(name, source):
    content = source.encode("utf-8-sig")
    bot = AsyncMock()
    bot.get_file.return_value = SimpleNamespace(file_path="remote/document", file_size=len(content))
    bot.download_file.side_effect = lambda path, destination: destination.write(content)
    summarize = AsyncMock(wraps=telegram.TutorSummarizer().__call__)
    caption = "Ученик: Я уже всё умею и путаю формулы."
    request = ToolRequest(
        request_id="job",
        work=caption,
        student_context="Пройдено: механика",
        uploads=(Upload(kind="document", name=name, file_id="doc-id"),),
    )
    result = asyncio.run(telegram.summarize_transcript(bot, summarize, request))
    bot.get_file.assert_awaited_once_with("doc-id")
    parsed = summarize.await_args.args[0]
    assert (
        parsed.work == source
        and not parsed.uploads
        and parsed.student_context == request.student_context
    )
    assert "Я путаю единицы давления" in result.summary and caption not in result.summary


@pytest.mark.parametrize(
    ("name", "kind", "count", "path", "size", "content", "download"),
    [
        ("lesson.pdf", "document", 1, "doc", 0, b"", False),
        ("lesson.txt", "audio", 1, "doc", 0, b"", False),
        ("lesson.txt", "document", 2, "doc", 0, b"", False),
        ("lesson.txt", "document", 1, None, 100, b"", False),
        ("lesson.txt", "document", 1, "doc", None, b"", False),
        ("lesson.txt", "document", 1, "doc", 400004, b"", False),
        ("lesson.txt", "document", 1, "doc", 1, b"\xff", True),
        ("lesson.txt", "document", 1, "doc", 1, b"\0", True),
        ("lesson.txt", "document", 1, "doc", 100001, b"x" * 100001, True),
    ],
    ids=[
        "pdf",
        "audio",
        "two-files",
        "no-path",
        "no-size",
        "byte-limit",
        "encoding",
        "nul",
        "char-limit",
    ],
)
def test_invalid_transcript_files_never_reach_the_model(
    name, kind, count, path, size, content, download
):
    bot = AsyncMock()
    bot.get_file.return_value = SimpleNamespace(file_path=path, file_size=size)
    bot.download_file.side_effect = lambda path, destination: destination.write(content)
    summarize = AsyncMock()
    uploads = (Upload(kind=kind, name=name, file_id="doc-id"),) * count
    request = ToolRequest(request_id="job", uploads=uploads)
    result = asyncio.run(telegram.summarize_transcript(bot, summarize, request))
    assert result.text and not result.summary
    assert bool(bot.download_file.await_count) == download
    summarize.assert_not_awaited()


@pytest.mark.parametrize("code", ["", "demo-code-1"])
def test_startup_with_demo_access_code(monkeypatch, code):
    async def scenario():
        bot = AsyncMock()
        bot.get_me.return_value = SimpleNamespace(username="bot")
        manager = AsyncMock()
        manager.__aenter__.return_value = bot
        monkeypatch.setattr(telegram, "Bot", lambda _: manager)
        dispatcher = SimpleNamespace(include_router=MagicMock(), start_polling=AsyncMock())
        monkeypatch.setattr(telegram, "Dispatcher", lambda: dispatcher)
        monkeypatch.setattr(telegram.LocalCatalog, "topics", lambda _: [])
        monkeypatch.setattr(telegram.Worker, "run_jobs", AsyncMock())
        monkeypatch.setattr(telegram.Worker, "run_outbox", AsyncMock())
        worker_factory = MagicMock(wraps=telegram.Worker)
        create_router = MagicMock(wraps=telegram.create_router)
        monkeypatch.setattr(telegram, "Worker", worker_factory)
        monkeypatch.setattr(telegram, "create_router", create_router)
        monkeypatch.setenv("TUTORING_ROUTER", "commands")
        monkeypatch.delenv("TUTORING_SUMMARIZER", raising=False)
        monkeypatch.setenv("TEACHER_ACCESS_CODE", code)
        settings = SimpleNamespace(database_url="unused", token="t", teacher_ids=frozenset({1}))
        await telegram.run(settings)
        assert create_router.call_args.args[0].access_code == code
        expected = None if code else frozenset({1})
        assert worker_factory.call_args.args[3] == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("code", ["short", "has space here", "кириллица-код"])
def test_startup_rejects_a_malformed_access_code(monkeypatch, code):
    monkeypatch.setenv("TEACHER_ACCESS_CODE", code)
    monkeypatch.setattr(telegram.LocalCatalog, "topics", lambda _: [])
    settings = SimpleNamespace(database_url="unused", token="t", teacher_ids=frozenset({1}))
    with pytest.raises(ValueError, match="TEACHER_ACCESS_CODE"):
        asyncio.run(telegram.run(settings))
