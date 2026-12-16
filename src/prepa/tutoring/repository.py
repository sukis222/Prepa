"""Atomic per-teacher updates. Network/LLM/PDF operations run outside transactions."""

import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from prepa.tutoring.state import Workspace


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Unit:
    state: Workspace
    invite: Callable[[str, str], Awaitable[None]]
    bind: Callable[[int, str], Awaitable[bool]]


class Repository(Protocol):
    def transaction(self, teacher_id: int) -> AbstractAsyncContextManager[Unit]: ...
    async def resolve(self, user_id: int) -> tuple[int, str] | None: ...
    async def invitation(self, token: str) -> tuple[int, str] | None: ...
    async def owners(self) -> list[int]: ...
    async def granted(self, user_id: int) -> bool: ...


class PostgresWorkflow:
    def __init__(self, dsn: str):
        self.dsn = dsn

    @asynccontextmanager
    async def transaction(self, teacher_id: int) -> AsyncIterator[Unit]:
        async with await AsyncConnection.connect(self.dsn, connect_timeout=10) as conn:
            await conn.execute("SET LOCAL lock_timeout = '10s'")
            await conn.execute("SET LOCAL statement_timeout = '15s'")
            await conn.execute(
                "INSERT INTO tutoring_workspaces(teacher_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (teacher_id,),
            )
            row = await (
                await conn.execute(
                    "SELECT payload FROM tutoring_workspaces WHERE teacher_id=%s FOR UPDATE",
                    (teacher_id,),
                )
            ).fetchone()
            assert row is not None
            state = Workspace.model_validate(row[0])

            async def invite(token: str, student_id: str) -> None:
                await conn.execute(
                    "INSERT INTO tutoring_invites(token_hash,teacher_id,student_id) "
                    "VALUES(%s,%s,%s) "
                    "ON CONFLICT (teacher_id,student_id) DO UPDATE "
                    "SET token_hash=excluded.token_hash, "
                    "expires_at=now()+interval '7 days'",
                    (token_hash(token), teacher_id, student_id),
                )

            async def bind(user_id: int, student_id: str) -> bool:
                cursor = await conn.execute(
                    "INSERT INTO tutoring_bindings(user_id,teacher_id,student_id) VALUES(%s,%s,%s) "
                    "ON CONFLICT DO NOTHING",
                    (user_id, teacher_id, student_id),
                )
                if cursor.rowcount != 1:
                    return False
                await conn.execute(
                    "DELETE FROM tutoring_invites WHERE teacher_id=%s AND student_id=%s",
                    (teacher_id, student_id),
                )
                return True

            yield Unit(state, invite, bind)
            await conn.execute(
                "UPDATE tutoring_workspaces SET payload=%s WHERE teacher_id=%s",
                (Jsonb(state.model_dump(mode="json")), teacher_id),
            )

    async def resolve(self, user_id: int) -> tuple[int, str] | None:
        async with await AsyncConnection.connect(self.dsn, connect_timeout=10) as conn:
            row = await (
                await conn.execute(
                    "SELECT teacher_id,student_id FROM tutoring_bindings WHERE user_id=%s",
                    (user_id,),
                )
            ).fetchone()
            return (int(row[0]), str(row[1])) if row else None

    async def invitation(self, token: str) -> tuple[int, str] | None:
        async with await AsyncConnection.connect(self.dsn, connect_timeout=10) as conn:
            row = await (
                await conn.execute(
                    "SELECT teacher_id,student_id FROM tutoring_invites "
                    "WHERE token_hash=%s AND expires_at>now()",
                    (token_hash(token),),
                )
            ).fetchone()
            return (int(row[0]), str(row[1])) if row else None

    async def granted(self, user_id: int) -> bool:
        """Whether the account became a teacher with the demo access code; read-only."""
        async with await AsyncConnection.connect(self.dsn, connect_timeout=10) as conn:
            row = await (
                await conn.execute(
                    "SELECT payload->>'granted_by_code' FROM tutoring_workspaces "
                    "WHERE teacher_id=%s",
                    (user_id,),
                )
            ).fetchone()
            return row is not None and row[0] == "true"

    async def owners(self) -> list[int]:
        async with await AsyncConnection.connect(self.dsn, connect_timeout=10) as conn:
            return [
                int(row[0])
                for row in await (
                    await conn.execute(
                        "SELECT teacher_id FROM tutoring_workspaces ORDER BY teacher_id"
                    )
                ).fetchall()
            ]
