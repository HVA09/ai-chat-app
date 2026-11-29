"""Tests for asynchronous Python tool execution."""

import asyncio
import threading
import time

from app.services.tools import registry


def test_python_tool_does_not_block_the_event_loop(monkeypatch):
    heartbeat_ran = threading.Event()

    def slow_execution(code):
        del code
        time.sleep(0.05)
        return "heartbeat-ran" if heartbeat_ran.is_set() else "event-loop-blocked"

    monkeypatch.setattr(registry, "execute_python_code", slow_execution)

    async def scenario():
        async def heartbeat():
            await asyncio.sleep(0.01)
            heartbeat_ran.set()

        heartbeat_task = asyncio.create_task(heartbeat())
        result = await registry._python({"code": "print('safe')"}, None)
        await heartbeat_task
        return result

    result = asyncio.run(scenario())
    assert result.succeeded is True
    assert result.content == "heartbeat-ran"
