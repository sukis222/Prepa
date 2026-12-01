"""Exercise aiogram adapter, startup and durable repository SQL boundary offline."""

import asyncio
import base64
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Chat, Message

from prepa.schemas.tutoring import StoredFile, Upload
from prepa.tutoring import telegram
from prepa.tutoring.repository import PostgresWorkflow
from prepa.tutoring.state import Notice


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
        buttons=(("OK", "/confirm"),),
        files=(StoredFile(name="test.pdf", content_base64=base64.b64encode(b"pdf").decode()),),
        uploads=tuple(Upload(kind=k, file_id=k) for k in ("photo", "document", "audio", "voice")),
    )
    asyncio.run(telegram.deliver(bot, item))
    assert bot.send_message.await_count == 3
    assert (
        bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        == "/confirm"
    )
    assert bot.send_document.await_count == 2
    for name in ("send_photo", "send_audio", "send_voice"):
        getattr(bot, name).assert_awaited_once()
    asyncio.run(telegram.deliver(bot, Notice(id="b", recipient=1, text="simple")))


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

    asyncio.run(scenario())


@pytest.mark.parametrize("use_llm", [False, True])
def test_startup_shutdown(monkeypatch, use_llm):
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
        llm = SimpleNamespace(aclose=AsyncMock())
        monkeypatch.setattr(telegram, "OpenRouterLLM", lambda _: llm)
        monkeypatch.setattr(telegram.OpenRouterSettings, "from_env", lambda: None)
        monkeypatch.setenv("TUTORING_ROUTER", "llm" if use_llm else "commands")
        await telegram.run(SimpleNamespace(database_url="unused", token="token", teacher_ids=None))
        dispatcher.start_polling.assert_awaited_once()
        if use_llm:
            llm.aclose.assert_awaited_once()

    asyncio.run(scenario())
