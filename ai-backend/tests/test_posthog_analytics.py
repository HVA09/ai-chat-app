import asyncio

from app.services import posthog_analytics as analytics


def test_send_event_requires_live_explicit_consent(monkeypatch):
    import httpx

    monkeypatch.setattr(analytics.settings, "POSTHOG_PROJECT_TOKEN", "token")
    monkeypatch.setattr(analytics.settings, "POSTHOG_HOST", "https://example.test")
    consent = {"enabled": False}
    monkeypatch.setattr(analytics, "_has_current_analytics_consent", lambda _id: consent["enabled"])
    requests = []

    class FakeResponse:
        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json):
            requests.append((url, json))
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    event = {"distinct_id": "42", "model": "model-a"}

    async def scenario():
        await analytics._send_event("ai_generation_completed", event)
        assert requests == []

        consent["enabled"] = True
        await analytics._send_event("ai_generation_completed", event)
        assert len(requests) == 1
        assert requests[0][1]["properties"]["distinct_id"] == "42"

        consent["enabled"] = False
        await analytics._send_event("ai_generation_completed", event)
        assert len(requests) == 1

    asyncio.run(scenario())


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
