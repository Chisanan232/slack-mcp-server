"""Socket Mode delivery tests that run the real Bolt app and handler.

Only the network edge is replaced: the WebSocket connect/close of the Socket Mode client, the Slack
``auth.test`` call Bolt makes to authorize a request, and the queue backend.
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Dict, Generator, List, Optional
from unittest import mock

import pytest
from abe.backends.message_queue.base.protocol import MessageQueueBackend
from pydantic import SecretStr
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest

from slack_mcp import settings as settings_mod
from slack_mcp.mcp.socket_mode import SocketModeConnectionError, SocketModeHandler


class RecordingBackend(MessageQueueBackend):
    """Queue backend that records what is published."""

    def __init__(self) -> None:
        self.published: List[tuple[str, Dict[str, Any]]] = []

    async def publish(self, topic: str, message: Dict[str, Any]) -> None:
        self.published.append((topic, message))

    async def consume(self, group: Optional[str] = None) -> AsyncIterator[Dict[str, Any]]:
        for _, message in self.published:
            yield message

    @classmethod
    def from_env(cls) -> "RecordingBackend":
        return cls()


def _events_api_request(inner: Dict[str, Any], envelope_id: str = "env-0001") -> SocketModeRequest:
    """A Socket Mode ``events_api`` request carrying a real-format Events API envelope."""
    return SocketModeRequest(
        type="events_api",
        envelope_id=envelope_id,
        accepts_response_payload=False,
        payload={
            "token": "dummy-verification-token",
            "team_id": "T0DUMMY01",
            "api_app_id": "A0DUMMY01",
            "event": inner,
            "type": "event_callback",
            "event_id": "Ev0DUMMY001",
            "event_time": 1700000000,
            "authorizations": [{"team_id": "T0DUMMY01", "user_id": "U0BOT0001", "is_bot": True}],
        },
    )


APP_MENTION = {
    "type": "app_mention",
    "user": "U0USER001",
    "text": "<@U0BOT0001> hello",
    "ts": "1700000000.000100",
    "channel": "C0DUMMY01",
    "event_ts": "1700000000.000100",
}


class FakeSlack:
    """Stands in for the network: counts connects/closes and records acks."""

    def __init__(self) -> None:
        self.connect = mock.AsyncMock()
        self.close = mock.AsyncMock()
        self.acks: List[Any] = []

    async def deliver(self, handler: SocketModeHandler, request: SocketModeRequest) -> None:
        """Deliver a request as the Socket Mode client would, through its registered listeners."""
        client = handler._websocket
        assert client is not None
        client.send_socket_mode_response = mock.AsyncMock(side_effect=lambda r: self.acks.append(r))
        for listener in client.socket_mode_request_listeners:
            await listener(client, request)


@pytest.fixture
def slack(monkeypatch: pytest.MonkeyPatch) -> Generator[FakeSlack, None, None]:
    fake = FakeSlack()
    monkeypatch.setenv("MCP_NO_ENV_FILE", "true")
    settings_mod._settings = None
    with (
        mock.patch.object(SocketModeClient, "connect", fake.connect),
        mock.patch.object(SocketModeClient, "close", fake.close),
        mock.patch(
            "slack_sdk.web.async_client.AsyncWebClient.auth_test",
            mock.AsyncMock(
                return_value=mock.MagicMock(
                    data={"ok": True, "user_id": "U0BOT0001", "bot_id": "B0DUMMY01", "team_id": "T0DUMMY01"},
                    get=lambda key, default=None: {
                        "user_id": "U0BOT0001",
                        "bot_id": "B0DUMMY01",
                        "team_id": "T0DUMMY01",
                    }.get(key, default),
                )
            ),
        ),
    ):
        yield fake
    settings_mod._settings = None


@pytest.fixture
def backend() -> Generator[RecordingBackend, None, None]:
    queue_backend = RecordingBackend()
    with mock.patch("slack_mcp.mcp.socket_mode.load_backend", return_value=queue_backend):
        yield queue_backend


def _handler() -> SocketModeHandler:
    return SocketModeHandler(app_token=SecretStr("dummy-app-token-for-tests"), bot_token=SecretStr("dummy-bot-token"))


_REAL_SLEEP = asyncio.sleep


@pytest.fixture
def instant_backoff() -> Generator[mock.AsyncMock, None, None]:
    """Skip the reconnect backoff only (finite delays >= 1s); leave every other sleep real."""

    async def fake_sleep(delay: float, *args: Any) -> None:
        if delay != float("inf") and delay >= 1:
            return
        await _REAL_SLEEP(delay, *args)

    with mock.patch("slack_mcp.mcp.socket_mode.asyncio.sleep", mock.AsyncMock(side_effect=fake_sleep)) as patched:
        yield patched


async def _until(condition: Any, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_event_is_acked_and_published_once_in_webhook_shape(slack: FakeSlack, backend: RecordingBackend) -> None:
    handler = _handler()
    task = asyncio.create_task(handler.start())
    await _until(lambda: slack.connect.await_count == 1)

    await slack.deliver(handler, _events_api_request(APP_MENTION))
    await _until(lambda: len(backend.published) >= 1)
    await asyncio.sleep(0.05)

    assert len(slack.acks) == 1 and slack.acks[0].envelope_id == "env-0001"
    assert len(backend.published) == 1
    topic, payload = backend.published[0]
    # Topic comes from (cached) settings, which other tests may override via env; compare to the live value.
    assert topic == settings_mod.get_settings().slack_events_topic
    # Same envelope shape the webhook endpoint publishes, so SlackEventConsumer unwraps it identically.
    assert payload["type"] == "event_callback"
    assert payload["event"]["type"] == "app_mention"
    assert payload["team_id"] == "T0DUMMY01" and payload["event_id"] == "Ev0DUMMY001"

    await handler.stop()
    await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_message_subtype_events_are_also_acked_and_published(slack: FakeSlack, backend: RecordingBackend) -> None:
    handler = _handler()
    task = asyncio.create_task(handler.start())
    await _until(lambda: slack.connect.await_count == 1)

    inner = {"type": "message", "subtype": "message_changed", "channel": "C0DUMMY01", "ts": "1700000002.000100"}
    await slack.deliver(handler, _events_api_request(inner, envelope_id="env-0002"))
    await _until(lambda: len(backend.published) >= 1)

    assert [ack.envelope_id for ack in slack.acks] == ["env-0002"]
    assert backend.published[0][1]["event"]["subtype"] == "message_changed"

    await handler.stop()
    await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_start_blocks_after_connecting_without_reconnect_loop(
    slack: FakeSlack, backend: RecordingBackend
) -> None:
    handler = _handler()
    task = asyncio.create_task(handler.start())
    await _until(lambda: slack.connect.await_count == 1)

    await asyncio.sleep(0.3)

    assert not task.done()
    assert slack.connect.await_count == 1

    await handler.stop()
    await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_stop_closes_connection_and_start_returns_cleanly(slack: FakeSlack, backend: RecordingBackend) -> None:
    handler = _handler()
    task = asyncio.create_task(handler.start())
    await _until(lambda: slack.connect.await_count == 1)

    await handler.stop()
    await asyncio.wait_for(task, timeout=2)  # returns, does not raise

    assert slack.close.await_count == 1
    assert handler._websocket is None
    await handler.stop()  # idempotent
    assert slack.close.await_count == 1


@pytest.mark.asyncio
async def test_failed_attempt_is_closed_before_retry_succeeds(
    slack: FakeSlack, backend: RecordingBackend, instant_backoff: mock.AsyncMock
) -> None:
    slack.connect.side_effect = [ConnectionError("network down"), None]
    handler = _handler()
    task = asyncio.create_task(handler.start())
    await _until(lambda: slack.connect.await_count == 2)

    assert slack.close.await_count == 1  # the failed first client, not left open
    assert not task.done()

    await handler.stop()
    await asyncio.wait_for(task, timeout=2)
    assert slack.close.await_count == 2


@pytest.mark.asyncio
async def test_persistent_failure_raises_after_retries_with_every_client_closed(
    slack: FakeSlack, backend: RecordingBackend, instant_backoff: mock.AsyncMock
) -> None:
    slack.connect.side_effect = ConnectionError("invalid_auth")
    handler = _handler()
    handler._max_reconnect_attempts = 3

    with pytest.raises(SocketModeConnectionError):
        await handler.start()

    assert slack.connect.await_count == 3
    assert slack.close.await_count == 3


def test_entry_exits_non_zero_when_socket_mode_retries_are_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    from slack_mcp.mcp.entry import main

    monkeypatch.setenv("SLACK_BOT_TOKEN", "dummy-bot-token")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-dummy-for-tests")  # entry requires the xapp- prefix
    settings_mod._settings = None
    try:
        with (
            mock.patch("slack_mcp.mcp.entry.setup_logging_from_args"),
            mock.patch.object(
                SocketModeHandler, "start", mock.AsyncMock(side_effect=SocketModeConnectionError("gave up"))
            ),
        ):
            with pytest.raises(SystemExit) as exit_info:
                main(["--transport", "socket-mode", "--no-env-file"])
    finally:
        settings_mod._settings = None

    assert exit_info.value.code == 1


@pytest.mark.asyncio
async def test_queue_publish_error_is_logged_and_does_not_break_delivery(
    slack: FakeSlack, backend: RecordingBackend
) -> None:
    attempts: List[str] = []

    async def failing_publish(topic: str, message: Dict[str, Any]) -> None:
        attempts.append(topic)
        raise RuntimeError("queue down")

    backend.publish = failing_publish  # type: ignore[method-assign]
    handler = _handler()
    task = asyncio.create_task(handler.start())
    await _until(lambda: slack.connect.await_count == 1)

    await slack.deliver(handler, _events_api_request(APP_MENTION))
    await _until(lambda: len(attempts) >= 1)  # Bolt runs the listener as a background task
    await asyncio.sleep(0.05)

    assert len(attempts) == 1
    assert len(slack.acks) == 1  # Slack is still acked, the failure is only logged

    await handler.stop()
    await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_unexpected_end_of_serving_is_treated_as_a_failed_attempt(
    slack: FakeSlack, backend: RecordingBackend, instant_backoff: mock.AsyncMock
) -> None:
    handler = _handler()
    handler._max_reconnect_attempts = 2

    with mock.patch(
        "slack_bolt.adapter.socket_mode.async_handler.AsyncSocketModeHandler.start_async",
        mock.AsyncMock(return_value=None),
    ) as serving:
        with pytest.raises(SocketModeConnectionError):
            await handler.start()

    assert serving.await_count == 2  # retried, not silently treated as a clean stop


@pytest.mark.asyncio
async def test_cancelling_start_propagates_cancellation(slack: FakeSlack, backend: RecordingBackend) -> None:
    handler = _handler()
    task = asyncio.create_task(handler.start())
    await _until(lambda: slack.connect.await_count == 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await handler.stop()
