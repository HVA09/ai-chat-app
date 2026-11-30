import asyncio

from app.services import posthog_analytics as analytics


def test_schedule_event_drops_when_pending_task_limit_reached(monkeypatch):
    monkeypatch.setattr(analytics.settings, "POSTHOG_PROJECT_TOKEN", "token")
    monkeypatch.setattr(analytics.settings, "POSTHOG_HOST", "https://example.test")
    monkeypatch.setattr(analytics, "_MAX_PENDING_EVENTS", 1)
    pending = set()
    monkeypatch.setattr(analytics, "_pending_tasks", pending)

    async def fake_send(event, properties):
        await asyncio.sleep(0)

    monkeypatch.setattr(analytics, "_send_event", fake_send)

    async def scenario():
        analytics._schedule_event("first", {})
        assert len(pending) == 1
        analytics._schedule_event("dropped", {})
        assert len(pending) == 1
        await asyncio.gather(*tuple(pending))

    asyncio.run(scenario())
