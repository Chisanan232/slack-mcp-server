"""Webhook endpoint -> in-memory queue -> SlackEventConsumer -> handler, with real Events API payloads."""

import asyncio
import json
import time
from typing import Any, AsyncIterator, Dict, Generator, List, Optional

import pytest
from abe.backends.message_queue.base.protocol import MessageQueueBackend
from fastapi.testclient import TestClient
from slack_sdk.signature import SignatureVerifier

import slack_mcp.webhook.server as server_mod
from slack_mcp import settings as settings_mod
from slack_mcp.mcp.app import mcp_factory
from slack_mcp.webhook.app import web_factory
from slack_mcp.webhook.event.consumer import SlackEventConsumer
from slack_mcp.webhook.event.handler.base import BaseSlackEventHandler
from slack_mcp.webhook.event.handler.decorator import DecoratorHandler
from slack_mcp.webhook.server import create_slack_app

SIGNING_SECRET = "dummy-signing-secret-for-tests"


class InMemoryQueueBackend(MessageQueueBackend):
    """Queue backend that hands published messages to a consumer through an asyncio.Queue."""

    def __init__(self) -> None:
        self._queue: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()

    async def publish(self, topic: str, message: Dict[str, Any]) -> None:
        self._queue.put_nowait(message)

    async def consume(self, group: Optional[str] = None) -> AsyncIterator[Dict[str, Any]]:
        while True:
            yield await self._queue.get()

    @classmethod
    def from_env(cls) -> "InMemoryQueueBackend":
        return cls()


class RecordingHandler(BaseSlackEventHandler):
    """Records which ``on_*`` method received which event."""

    def __init__(self) -> None:
        self.calls: List[tuple[str, Dict[str, Any]]] = []

    async def on_app_mention(self, event: Dict[str, Any]) -> None:
        self.calls.append(("on_app_mention", event))

    async def on_message(self, event: Dict[str, Any]) -> None:
        self.calls.append(("on_message", event))

    async def on_message__bot_message(self, event: Dict[str, Any]) -> None:
        self.calls.append(("on_message__bot_message", event))


def _envelope(inner: Dict[str, Any], event_id: str = "Ev0DUMMY001") -> Dict[str, Any]:
    """Build an Events API ``event_callback`` envelope in the format Slack sends."""
    return {
        "token": "dummy-verification-token",
        "team_id": "T0DUMMY01",
        "api_app_id": "A0DUMMY01",
        "event": inner,
        "type": "event_callback",
        "event_id": event_id,
        "event_time": 1700000000,
        "authorizations": [{"enterprise_id": None, "team_id": "T0DUMMY01", "user_id": "U0BOT0001", "is_bot": True}],
        "is_ext_shared_channel": False,
    }


APP_MENTION = {
    "type": "app_mention",
    "user": "U0USER001",
    "text": "<@U0BOT0001> hello",
    "ts": "1700000000.000100",
    "channel": "C0DUMMY01",
    "event_ts": "1700000000.000100",
}


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Generator[InMemoryQueueBackend, None, None]:
    monkeypatch.setenv("MCP_NO_ENV_FILE", "true")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SIGNING_SECRET)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "dummy-token-for-tests")
    settings_mod._settings = None
    queue_backend = InMemoryQueueBackend()
    monkeypatch.setattr(server_mod, "_queue_backend", queue_backend)
    yield queue_backend
    settings_mod._settings = None


def _post_signed(client: TestClient, payload: Dict[str, Any]) -> None:
    body = json.dumps(payload)
    timestamp = str(int(time.time()))
    signature = SignatureVerifier(SIGNING_SECRET).generate_signature(timestamp=timestamp, body=body)
    response = client.post(
        "/slack/events",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Slack-Request-Timestamp": timestamp,
            "X-Slack-Signature": signature,
        },
    )
    assert response.status_code == 200


async def _consume_n(consumer: SlackEventConsumer, expected: int, handler: Any, seen: Any) -> None:
    task = asyncio.create_task(consumer.run(handler=handler.handle_event))
    try:
        for _ in range(100):
            if seen() >= expected:
                break
            await asyncio.sleep(0.02)
    finally:
        await consumer.shutdown()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _publish_via_webhook(payloads: List[Dict[str, Any]]) -> None:
    # the app singleton closes over the backend it was created with, so rebuild it per test
    web_factory.reset()
    mcp_factory.reset()
    mcp_factory.create()
    web_factory.create()
    client = TestClient(create_slack_app())
    for payload in payloads:
        _post_signed(client, payload)


@pytest.mark.asyncio
async def test_app_mention_reaches_on_app_mention_once_with_envelope_metadata(backend: InMemoryQueueBackend) -> None:
    handler = RecordingHandler()
    consumer = SlackEventConsumer(backend=backend, handler=handler)
    _publish_via_webhook([_envelope(APP_MENTION)])

    await _consume_n(consumer, 1, handler, lambda: len(handler.calls))

    assert [name for name, _ in handler.calls] == ["on_app_mention"]
    event = handler.calls[0][1]
    assert event["type"] == "app_mention"
    assert event["text"] == "<@U0BOT0001> hello"
    assert event["team_id"] == "T0DUMMY01"
    assert event["event_id"] == "Ev0DUMMY001"
    assert event["api_app_id"] == "A0DUMMY01"


@pytest.mark.asyncio
async def test_decorator_handler_registered_by_type_is_called(backend: InMemoryQueueBackend) -> None:
    decorator_handler = DecoratorHandler()
    received: List[Dict[str, Any]] = []

    @decorator_handler.app_mention
    async def on_mention(event: Dict[str, Any]) -> None:
        received.append(event)

    consumer = SlackEventConsumer(backend=backend, handler=decorator_handler)
    _publish_via_webhook([_envelope(APP_MENTION)])

    await _consume_n(consumer, 1, decorator_handler, lambda: len(received))

    assert len(received) == 1
    assert received[0]["type"] == "app_mention"
    assert received[0]["team_id"] == "T0DUMMY01"


@pytest.mark.asyncio
async def test_message_subtype_dispatches_to_on_message_subtype(backend: InMemoryQueueBackend) -> None:
    handler = RecordingHandler()
    consumer = SlackEventConsumer(backend=backend, handler=handler)
    inner = {
        "type": "message",
        "subtype": "bot_message",
        "text": "from a bot",
        "ts": "1700000001.000100",
        "channel": "C0DUMMY01",
        "bot_id": "B0DUMMY01",
    }
    _publish_via_webhook([_envelope(inner, event_id="Ev0DUMMY002")])

    await _consume_n(consumer, 1, handler, lambda: len(handler.calls))

    assert [name for name, _ in handler.calls] == ["on_message__bot_message"]
    assert handler.calls[0][1]["event_id"] == "Ev0DUMMY002"


@pytest.mark.asyncio
async def test_unparseable_envelope_fallback_path_still_dispatches(backend: InMemoryQueueBackend) -> None:
    """An envelope that fails SlackEventModel validation is published raw and must still dispatch."""
    handler = RecordingHandler()
    consumer = SlackEventConsumer(backend=backend, handler=handler)
    envelope = _envelope(APP_MENTION)
    del envelope["token"]  # required by SlackEventModel -> deserialize fails -> fallback publish
    _publish_via_webhook([envelope])

    await _consume_n(consumer, 1, handler, lambda: len(handler.calls))

    assert [name for name, _ in handler.calls] == ["on_app_mention"]
    assert handler.calls[0][1]["team_id"] == "T0DUMMY01"
