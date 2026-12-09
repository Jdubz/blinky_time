"""Tests for the device protocol (command/response handling)."""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

from blinky_server.device.protocol import DeviceProtocol

from .mock_transport import MockTransport


@pytest_asyncio.fixture
async def transport() -> MockTransport:
    t = MockTransport()
    await t.connect()
    return t


@pytest.fixture
def protocol(transport: MockTransport) -> DeviceProtocol:
    return DeviceProtocol(transport)  # type: ignore[arg-type]


async def test_get_info(protocol: DeviceProtocol) -> None:
    info = await protocol.get_info()
    assert info["version"] == "1.0.1"
    assert info["device"]["name"] == "Long Tube"
    assert info["device"]["leds"] == 240


async def test_get_settings(protocol: DeviceProtocol) -> None:
    settings = await protocol.get_settings()
    assert len(settings) == 2
    assert settings[0]["name"] == "basespawnchance"
    assert settings[0]["cat"] == "fire"


async def test_set_setting(protocol: DeviceProtocol) -> None:
    resp = await protocol.set_setting("basespawnchance", 0.8)
    assert "OK" in resp
    assert "basespawnchance" in resp


async def test_set_generator(protocol: DeviceProtocol) -> None:
    resp = await protocol.set_generator("water")
    assert "Water" in resp


async def test_set_effect(protocol: DeviceProtocol) -> None:
    resp = await protocol.set_effect("hue")
    assert "hue" in resp


async def test_save_settings(protocol: DeviceProtocol) -> None:
    resp = await protocol.save_settings()
    assert "OK" in resp


async def test_load_settings(protocol: DeviceProtocol) -> None:
    resp = await protocol.load_settings()
    assert "OK" in resp


async def test_restore_defaults(protocol: DeviceProtocol) -> None:
    resp = await protocol.restore_defaults()
    assert "OK" in resp


async def test_slow_flash_commands_get_longer_timeout_floor(
    transport: MockTransport,
) -> None:
    """save/load get the 10 s floor on the 2 s serial path; other commands keep
    the base timeout. Regression guard for the deploy-critical fix (PR #148):
    a successful `save` was being timed out at 2 s, so deploy.sh reported
    FAILURE on a successful flash. Keyed on the first whitespace token.
    """
    from blinky_server.device import protocol as proto_mod

    proto = DeviceProtocol(transport)  # type: ignore[arg-type]
    captured: list[float] = []

    async def _capture(
        command: str, timeout: float, ack: bool = False, until: object = None
    ) -> str:
        captured.append(timeout)
        return "OK"

    proto._send_and_collect = _capture  # type: ignore[method-assign]

    # Serial base is 2 s (COMMAND_TIMEOUT_S); the slow-flash floor is 10 s.
    await proto.send_command("save")
    assert captured[-1] == proto_mod.SLOW_FLASH_COMMAND_TIMEOUT_S
    await proto.send_command("load")
    assert captured[-1] == proto_mod.SLOW_FLASH_COMMAND_TIMEOUT_S
    # First-token keying: `save <arg>` still gets the floor.
    await proto.send_command("save foo")
    assert captured[-1] == proto_mod.SLOW_FLASH_COMMAND_TIMEOUT_S
    # A non-flash command keeps the base serial timeout.
    await proto.send_command("ble")
    assert captured[-1] == proto_mod.COMMAND_TIMEOUT_S
    # An explicit timeout argument always wins over the floor.
    await proto.send_command("save", timeout=1.5)
    assert captured[-1] == 1.5


async def test_slow_flash_floor_never_shortens_ble_timeout() -> None:
    """On BLE (15 s base) the 10 s floor must NOT shorten the timeout —
    ``max(base, floor)`` keeps the more generous ceiling.
    """
    from blinky_server.device import protocol as proto_mod

    ble_transport = MockTransport(transport_type="ble")
    await ble_transport.connect()
    proto = DeviceProtocol(ble_transport)  # type: ignore[arg-type]
    captured: list[float] = []

    async def _capture(
        command: str, timeout: float, ack: bool = False, until: object = None
    ) -> str:
        captured.append(timeout)
        return "OK"

    proto._send_and_collect = _capture  # type: ignore[method-assign]

    await proto.send_command("save")
    assert captured[-1] == proto_mod.BLE_COMMAND_TIMEOUT_S


async def test_stream_start_stop(protocol: DeviceProtocol) -> None:
    assert not protocol.streaming

    await protocol.start_stream("on")
    assert protocol.streaming

    await protocol.stop_stream()
    assert not protocol.streaming


async def test_command_pauses_streaming(protocol: DeviceProtocol, transport: MockTransport) -> None:
    """Commands sent while streaming should auto-pause/resume."""
    await protocol.start_stream("on")
    assert protocol.streaming

    # Sending a non-stream command should pause, then resume
    transport._sent_commands.clear()
    resp = await protocol.send_command("ble")
    assert "BLE" in resp

    # Check that stream off was sent before the command
    cmds = transport.sent_commands
    assert "stream off" in cmds
    # And stream on was sent after
    assert "stream on" in cmds


async def test_send_command_basic(protocol: DeviceProtocol) -> None:
    resp = await protocol.send_command("ble")
    assert "[BLE]" in resp


async def test_stream_line_callback(protocol: DeviceProtocol, transport: MockTransport) -> None:
    """Streaming JSON lines should be routed to the stream callback."""
    received: list[str] = []
    protocol.on_stream_line(lambda line: received.append(line))

    # Inject audio data (simulates device streaming)
    audio_line = json.dumps({"a": {"l": 0.5, "t": 0.1}})
    transport.inject_line(audio_line)

    assert len(received) == 1
    assert '"a"' in received[0]


async def test_raw_line_callback(protocol: DeviceProtocol, transport: MockTransport) -> None:
    """Non-JSON lines should be routed to the raw line callback."""
    received: list[str] = []
    protocol.on_raw_line(lambda line: received.append(line))

    transport.inject_line("some log output")
    assert received == ["some log output"]


async def test_json_response_during_command(
    protocol: DeviceProtocol, transport: MockTransport
) -> None:
    """JSON responses (like json info) should be collected, not routed to stream."""
    stream_received: list[str] = []
    protocol.on_stream_line(lambda line: stream_received.append(line))

    info = await protocol.get_info()
    # The JSON response should have been parsed, not sent to stream callback
    assert info["version"] == "1.0.1"
    assert len(stream_received) == 0


async def test_parse_json_response_full() -> None:
    result = DeviceProtocol._parse_json_response('{"key": "value"}')
    assert result == {"key": "value"}


async def test_parse_json_response_multiline() -> None:
    text = 'some prefix\n{"key": "value"}\nsome suffix'
    result = DeviceProtocol._parse_json_response(text)
    assert result == {"key": "value"}


async def test_parse_json_response_empty() -> None:
    result = DeviceProtocol._parse_json_response("")
    assert result == {}


async def test_parse_json_response_raw_fallback() -> None:
    result = DeviceProtocol._parse_json_response("not json at all")
    assert result == {"raw": "not json at all"}


async def test_an_alert_inside_a_command_response_is_still_an_alert(
    protocol: DeviceProtocol,
) -> None:
    """A firmware [ASSERT] / [FALLBACK] line that arrives while a command's response is being
    collected goes to the response buffer, and must still reach the alert hook (#351 review)."""
    seen: list[str] = []
    raw: list[str] = []
    protocol.on_alert(seen.append)
    protocol.on_raw_line(raw.append)
    protocol._pending = True  # collecting a response
    protocol._handle_line("[FALLBACK] clock sync: no millis")
    protocol._pending = False
    protocol._handle_line("[ASSERT] onset evidence rate out of range")
    protocol._handle_line("plain log line")
    assert seen == ["[FALLBACK] clock sync: no millis", "[ASSERT] onset evidence rate out of range"]
    assert protocol._response_buf[-1] == "[FALLBACK] clock sync: no millis"  # still in it
    assert raw == ["[ASSERT] onset evidence rate out of range", "plain log line"]


class StreamingTransport(MockTransport):
    """Like the hat: after "OK debug" the device streams a line every 20 ms until stopped, so
    a reply never goes quiet for the line timeout."""

    def __init__(self) -> None:
        super().__init__()
        self.task: asyncio.Task[None] | None = None

    async def write_line(self, line: str) -> None:
        await super().write_line(line)
        if line.startswith("stream ") and line != "stream off" and self.task is None:
            self.task = asyncio.get_running_loop().create_task(self._stream())
        elif line == "stream off" and self.task is not None:
            self.task.cancel()
            self.task = None

    async def _stream(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(0.02)
            n += 1
            self._emit_line(json.dumps({"a": {"l": 0.1}, "n": n}))


async def test_a_stream_command_ends_at_its_ack_though_the_stream_never_pauses() -> None:
    t = StreamingTransport()
    await t.connect()
    p = DeviceProtocol(t)  # type: ignore[arg-type]
    lines: list[str] = []
    p.on_stream_line(lines.append)
    try:
        resp = await p.send_command("stream debug", timeout=2.0)
        assert resp.startswith("OK")
        await asyncio.sleep(0.2)
        assert lines, "the stream after the ack goes to the stream subscribers"
        # A command while streaming: the pause ("stream off") ends at its ack too.
        assert "Water" in await p.send_command("gen water", timeout=2.0)
    finally:
        if t.task:
            t.task.cancel()


def test_a_json_reply_with_a_firmware_log_line_in_it_still_parses() -> None:
    """The first full staging run lost its validation to a `json info` reply that began with
    a firmware log line (#357): the reply's object is found line by line."""
    from blinky_server.device.protocol import json_object_from

    info = {"version": "b216-dev-5b572ba4", "millis": 775566}
    got, others = json_object_from("[NN] ready=no error=0\n" + json.dumps(info), "version")
    assert got == info and others == ["[NN] ready=no error=0"]
    got, others = json_object_from(json.dumps(info), "version")
    assert got == info and others == []
    # A stream line that is JSON but isn't the reply is kept aside, not mistaken for it.
    got, others = json_object_from('{"a": {"l": 0.1}}\n' + json.dumps(info), "version")
    assert got == info and others == ['{"a": {"l": 0.1}}']


def test_a_reply_without_the_object_says_what_it_got() -> None:
    from blinky_server.device.protocol import json_object_from

    with pytest.raises(ValueError, match=r"no JSON object with 'version'.*\[NN\] ready"):
        json_object_from("[NN] ready=no error=0\n{truncated", "version")


async def test_a_command_that_times_out_still_restores_the_stream(
    protocol: DeviceProtocol, transport: MockTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clock sync keeps going after one of its json info samples times out; the stream it
    paused must come back, or the run records nothing (#394 review)."""
    await protocol.start_stream("fast")
    real = transport._generate_response
    monkeypatch.setattr(
        transport, "_generate_response", lambda c: None if c == "json info" else real(c)
    )
    transport._sent_commands.clear()
    with pytest.raises(TimeoutError):
        await protocol.send_command("json info", timeout=0.2)
    assert protocol.streaming
    assert transport.sent_commands[-1] == "stream fast"


async def test_a_timed_command_reports_when_the_reply_line_arrived(
    protocol: DeviceProtocol,
) -> None:
    """The reply is finalized a silence gap after it arrives; a clock sync needs the arrival."""
    import time

    t0 = time.time()
    resp, sent_at, line_times = await protocol.send_command_timed("json info")
    t1 = time.time()
    assert '"millis"' in resp or "version" in resp
    assert t0 <= sent_at <= line_times[0] <= t1
    assert len(line_times) == len(resp.split("\n"))
    # The line arrived ~10 ms after sending (mock latency); the call returned a gap later.
    assert line_times[0] - sent_at < 0.05
    assert t1 - line_times[0] >= 0.09


class LateReplyTransport(MockTransport):
    """A transport whose write returns before the reply arrives (BLE): each reply comes a
    while after its command, the pause's acknowledgement later than the others."""

    DELAY_S = 0.05
    PAUSE_DELAY_S = 0.1

    async def write_line(self, line: str) -> None:
        if not self._connected:
            raise ConnectionError("Not connected")
        self._sent_commands.append(line)
        response = self._generate_response(line)
        if response is not None:
            delay = self.PAUSE_DELAY_S if line == "stream off" else self.DELAY_S
            asyncio.get_running_loop().call_later(delay, self._emit_line, response)


async def test_a_late_resume_ack_is_not_taken_for_the_next_commands_pause() -> None:
    """The stream's resume after a command is acknowledged before the lock is released: its
    late "OK" must not end the next command's pause, or that command's reply carries the
    real pause acknowledgement (#355 review)."""
    t = LateReplyTransport()
    await t.connect()
    p = DeviceProtocol(t)  # type: ignore[arg-type]
    await p.start_stream("fast")
    assert "Water" in await p.send_command("gen water", timeout=2.0)
    resp = await p.send_command("set basespawnchance 0.8", timeout=2.0)
    assert resp == "OK basespawnchance = 0.8"
    assert p.streaming
    assert t.sent_commands[-3:] == ["stream off", "set basespawnchance 0.8", "stream fast"]
