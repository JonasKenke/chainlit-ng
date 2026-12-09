"""SQLAlchemy storage tests for scheduled after-hook inputs."""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from chainlit.data.sql_alchemy import SQLAlchemyDataLayer

TASK = {
    "id": "task-1",
    "userId": "user-1",
    "userIdentifier": "one@example.com",
    "prompt": "hello",
    "chatProfile": None,
    "model": None,
    "cron": "0 9 * * 1-5",
    "timezone": "UTC",
    "enabled": True,
    "afterHooks": ["alert"],
    "afterHookInputs": {"alert": {"to": "a@b.com"}},
    "nextRunAt": "2099-01-01T09:00:00Z",
    "manualRunRequestedAt": None,
    "lastRunAt": None,
    "lastStatus": None,
    "lastError": None,
    "lastThreadId": None,
    "leaseId": None,
    "leaseUntil": None,
    "createdAt": "now",
    "updatedAt": "now",
}


@pytest.mark.asyncio
async def test_sqlalchemy_round_trip_after_hook_inputs(tmp_path):
    layer = SQLAlchemyDataLayer(conninfo=f"sqlite+aiosqlite:///{tmp_path}/tasks.db")
    created = await layer.create_scheduled_task(dict(TASK))
    assert created["afterHookInputs"] == {"alert": {"to": "a@b.com"}}

    fetched = await layer.get_scheduled_task("task-1")
    assert fetched["afterHookInputs"] == {"alert": {"to": "a@b.com"}}

    updated = await layer.update_scheduled_task(
        {
            **TASK,
            "afterHookInputs": {"alert": {"to": "b@c.com", "cc": "d@e.com"}},
            "updatedAt": "later",
        }
    )
    assert updated["afterHookInputs"] == {"alert": {"to": "b@c.com", "cc": "d@e.com"}}
    fetched = await layer.get_scheduled_task("task-1")
    assert fetched["afterHookInputs"] == {"alert": {"to": "b@c.com", "cc": "d@e.com"}}
    listed = await layer.list_scheduled_tasks("user-1")
    assert listed[0]["afterHookInputs"] == {"alert": {"to": "b@c.com", "cc": "d@e.com"}}


@pytest.mark.asyncio
async def test_sqlalchemy_migrates_existing_table_without_inputs_column(tmp_path):
    db_path = tmp_path / "old.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE scheduled_tasks (
                    "id" TEXT PRIMARY KEY,
                    "userId" TEXT NOT NULL,
                    "userIdentifier" TEXT NOT NULL,
                    "prompt" TEXT NOT NULL,
                    "chatProfile" TEXT,
                    "model" TEXT,
                    "cron" TEXT NOT NULL,
                    "timezone" TEXT NOT NULL,
                    "enabled" BOOLEAN NOT NULL DEFAULT TRUE,
                    "afterHooks" TEXT NOT NULL DEFAULT '[]',
                    "nextRunAt" TEXT NOT NULL,
                    "manualRunRequestedAt" TEXT,
                    "lastRunAt" TEXT,
                    "lastStatus" TEXT,
                    "lastError" TEXT,
                    "lastThreadId" TEXT,
                    "leaseId" TEXT,
                    "leaseUntil" TEXT,
                    "createdAt" TEXT NOT NULL,
                    "updatedAt" TEXT NOT NULL
                )
                """
            )
        )
        await conn.execute(
            text(
                """
                INSERT INTO scheduled_tasks
                ("id", "userId", "userIdentifier", "prompt", "chatProfile", "model",
                 "cron", "timezone", "enabled", "afterHooks", "nextRunAt",
                 "createdAt", "updatedAt")
                VALUES ('task-1', 'user-1', 'one@example.com', 'hello', NULL, NULL,
                        '0 9 * * 1-5', 'UTC', 1, '[]', '2099-01-01T09:00:00Z',
                        'now', 'now')
                """
            )
        )
    await engine.dispose()

    layer = SQLAlchemyDataLayer(conninfo=f"sqlite+aiosqlite:///{db_path}")
    tasks = await layer.list_scheduled_tasks("user-1")
    assert tasks[0]["afterHookInputs"] == {}

    created = await layer.create_scheduled_task(dict(TASK, id="task-2"))
    assert created["afterHookInputs"] == {"alert": {"to": "a@b.com"}}
