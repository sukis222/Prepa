"""Opt-in PostgreSQL smoke. Uses a disposable database supplied by TEST_DATABASE_URL.

No Telegram or LLM requests. Refuses a database containing any existing workflow data.
Run only against a disposable test DB, never the application database.
"""

import asyncio
import base64
import os
import re
from pathlib import Path
from unittest.mock import AsyncMock

from psycopg import AsyncConnection

from prepa.db.migrate import migrate
from prepa.schemas.tutoring import StoredFile, ToolResult
from prepa.tutoring.catalog import BankDocuments, LessonBuilder, LocalCatalog
from prepa.tutoring.orchestrator import Orchestrator
from prepa.tutoring.repository import PostgresWorkflow
from prepa.tutoring.tools import build_router
from prepa.tutoring.worker import Worker


async def main(dsn: str) -> None:
    repo = PostgresWorkflow(dsn)
    if await repo.owners():
        raise RuntimeError("Use an empty disposable database")
    service = Orchestrator(repo, frozenset({99001}), "offline_test_bot", "topics")
    serial = 0

    async def say(user: int, text: str) -> str | None:
        nonlocal serial
        serial += 1
        return await service.handle(user, text, event_id=f"integration-{serial}")

    for text in ("/student", "Synthetic pupil", "@synthetic_pupil"):
        await say(99001, text)
    async with repo.transaction(99001) as unit:
        pupil = next(iter(unit.state.students))
        token = re.search(
            r"join_([\w-]+)", max(unit.state.outbox.values(), key=lambda item: item.created_at).text
        )
        assert token is not None
        link = token[1]
    await say(99002, "/start join_" + link)
    await say(99001, f"/bind {pupil} 99002")
    assert await repo.resolve(99002) == (99001, pupil)
    assert await repo.invitation(link) is None
    for text in ("/lesson", "1.13.2", "2 1", "/confirm"):
        await say(99001, text)
    async with repo.transaction(99001) as unit:
        job_id = next(iter(unit.state.jobs))
    files = (StoredFile(name="lesson.pdf", content_base64=base64.b64encode(b"%PDF-test").decode()),)
    handler = AsyncMock(return_value=ToolResult(text="Local test result", files=files))
    # Recreate repository/service/worker: queue and bindings must be reconstructed from SQL.
    repo = PostgresWorkflow(dsn)
    engine = os.environ.get("TEST_LATEX_ENGINE")
    tool = (
        LessonBuilder(LocalCatalog(Path(".")), BankDocuments(Path("."), engine=engine))
        if engine
        else handler
    )
    worker = Worker(repo, build_router(tool), AsyncMock())
    assert await worker.process(99001)
    async with repo.transaction(99001) as unit:
        completed = unit.state.jobs[job_id]
        assert completed.status == "ready", completed.error
        assert completed.result is not None
        files = tuple(f for f in completed.result.files if f.audience == "student")
    await say(99001, f"/send {job_id} {pupil}")
    service = Orchestrator(repo, frozenset({99001}), "offline_test_bot", "topics")
    await say(99002, "/result " + job_id)
    async with repo.transaction(99001) as unit:
        assert max(unit.state.outbox.values(), key=lambda item: item.created_at).files == files
    for text in ("/summary " + pupil, "Synthetic transcript"):
        await say(99001, text)
    assert await worker.process(99001)
    async with repo.transaction(99001) as unit:
        summary = max(unit.state.jobs.values(), key=lambda item: item.created_at).id
    for text in (
        "/summary_text " + summary,
        "Studied pressure.",
        "Pressure: needs practice.",
        "/confirm_summary " + summary,
    ):
        await say(99001, text)
    restored = PostgresWorkflow(dsn)
    async with restored.transaction(99001) as unit:
        assert unit.state.students[pupil].journal
        assert unit.state.students[pupil].compact == "Pressure: needs practice."

    # Concurrent transactions serialize per tenant; neither appended note is lost.
    async def append(value: str) -> None:
        async with restored.transaction(99001) as unit:
            unit.state.students[pupil].journal.append(value)

    await asyncio.gather(append("A"), append("B"))
    async with restored.transaction(99001) as unit:
        assert set(unit.state.students[pupil].journal[-2:]) == {"A", "B"}
    # A rollback cannot publish an incomplete workspace.
    try:
        async with restored.transaction(99001) as unit:
            unit.state.students.clear()
            raise ValueError("rollback")
    except ValueError:
        pass
    async with restored.transaction(99001) as unit:
        assert pupil in unit.state.students
    async with await AsyncConnection.connect(dsn) as conn:
        row = await (await conn.execute("SELECT count(*) FROM schema_migrations")).fetchone()
        assert row and row[0] == 5
    print("PostgreSQL E2E passed: invitations, roles, queue, files, context, concurrency, rollback")


if __name__ == "__main__":
    database = os.environ["TEST_DATABASE_URL"]
    migrate(database, Path("migrations"))
    asyncio.run(main(database))
