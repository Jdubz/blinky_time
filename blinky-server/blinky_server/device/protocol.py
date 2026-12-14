import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from ..transport.base import Transport

log = logging.getLogger(__name__)

COMMAND_TIMEOUT_S = 2.0
RESPONSE_LINE_TIMEOUT_S = 0.1  # Gap between lines to finalize response

# BLE is much slower — MTU fragmentation adds 200-500ms gaps between lines.
# Large responses (json settings ~3KB) need time to arrive at degraded BLE rates.
# Quick commands still return fast thanks to BLE_RESPONSE_LINE_TIMEOUT_S.
BLE_COMMAND_TIMEOUT_S = 15.0
BLE_RESPONSE_LINE_TIMEOUT_S = 0.5

# Flash-persisting commands can take several seconds — longer than the normal
# 2 s serial command timeout. `save` is the real offender: it does a LittleFS
# erase+write. Observed on deploy.sh's post-flash `save` step: the device
# completes the save but the server times out waiting for "OK", so the whole
# deploy reports FAILURE on a successful flash. `load` is a read (config
# reload) and is usually fast, but it's included defensively — it touches the
# same filesystem, often runs immediately after a `save` while flash is still
# settling, and a too-short floor on it would produce the same false-failure.
# Raising the floor on a fast command is harmless (the timeout is a ceiling,
# not a delay). (BLE already uses 15 s, so this only bites the serial path,
# but the rule lives in one place and applies uniformly.) Keyed on the first
# whitespace token so `save`, `load`, and any future `save <arg>` form match.
SLOW_FLASH_COMMANDS = frozenset({"save", "load"})
SLOW_FLASH_COMMAND_TIMEOUT_S = 10.0


def json_object_from(response: str, key: str) -> tuple[dict[str, Any], list[str]]:
    """The JSON object carrying ``key`` in a command's reply, and the reply's other lines.

    The firmware prints log lines (``[NN] ready=...``, ``[ASSERT] ...``) whenever they
    happen, so one can land inside a reply: the first staging run on the hat lost its
    validation to a ``json info`` reply that began with one (#357). The reply's object is
    found line by line; ValueError (with the reply's start) when no line holds one.
    """
    others: list[str] = []
    found: dict[str, Any] | None = None
    for line in response.splitlines():
        text = line.strip()
        if found is None and text.startswith("{"):
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict) and key in obj:
                found = obj
                continue
        if text:
            others.append(text)
    if found is None:
        raise ValueError(
            f"no JSON object with {key!r} in the reply ({len(response)} chars): {response[:200]!r}"
        )
    return found, others


def _is_ok_line(line: str) -> bool:
    return line.startswith("OK")


class DeviceProtocol:
    """Stateful command/response protocol handler for a single device.

    Handles:
    - Sending commands and collecting multi-line responses
    - Auto-pausing/resuming streaming around commands
    - Routing streaming data (audio, battery, status) to subscribers
    """

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self._streaming = False
        self._streaming_mode = "on"  # Track mode: "on", "fast", "debug", etc.
        self._command_lock = asyncio.Lock()

        # Adjust timeouts for transport speed
        is_ble = transport.transport_type == "ble"
        self._cmd_timeout = BLE_COMMAND_TIMEOUT_S if is_ble else COMMAND_TIMEOUT_S
        self._line_timeout = BLE_RESPONSE_LINE_TIMEOUT_S if is_ble else RESPONSE_LINE_TIMEOUT_S

        # Response collection state
        self._response_buf: list[str] = []
        self._response_times: list[float] = []  # time.time() each response line arrived
        self._last_timing: tuple[float, list[float]] = (0.0, [])
        self._response_event = asyncio.Event()
        self._response_timer: asyncio.TimerHandle | None = None
        self._pending = False
        self._cancelled = False
        # The pending command's reply ends at the first line this accepts (stream commands:
        # their "OK" line; send_until: the caller's), instead of at a silence gap.
        self._until: Callable[[str], bool] | None = None

        # Streaming data callbacks
        self._on_stream_line: Callable[[str], None] | None = None
        self._on_raw_line: Callable[[str], None] | None = None
        self._on_alert: Callable[[str], None] | None = None

        # Wire up the transport line callback
        transport.on_line(self._handle_line)

    @property
    def streaming(self) -> bool:
        return self._streaming

    def on_stream_line(self, callback: Callable[[str], None]) -> None:
        """Register callback for streaming JSON lines (audio, battery, etc.)."""
        self._on_stream_line = callback

    def on_raw_line(self, callback: Callable[[str], None]) -> None:
        """Register callback for non-streaming lines (log output, etc.)."""
        self._on_raw_line = callback

    def on_alert(self, callback: Callable[[str], None]) -> None:
        """Register callback for firmware [ASSERT] / [FALLBACK] lines. It sees every one,
        including those that arrive in the middle of a command's response."""
        self._on_alert = callback

    async def send_command(self, command: str, timeout: float | None = None) -> str:
        """Send a command and wait for the multi-line response.

        Automatically pauses/resumes streaming if active.
        """
        response, _, _ = await self._command(command, timeout)
        return response

    async def send_until(self, command: str, until: Callable[[str], bool], timeout: float) -> str:
        """``send_command`` whose reply ends at the first line ``until`` accepts (that line is
        the reply's last), not after a silence gap: for request/response loops such as signed
        OTA's chunk lines, where a gap per line would dominate. TimeoutError if no such line."""
        response, _, _ = await self._command(command, timeout, until=until)
        return response

    async def send_command_timed(
        self, command: str, timeout: float | None = None
    ) -> tuple[str, float, list[float]]:
        """``send_command``, plus when the command line was written (``time.time()``) and when
        each reply line arrived, in the order of the response's lines. For clock syncs: the
        method's own return comes a silence gap after the reply, and while streaming it also
        includes pausing the stream first."""
        return await self._command(command, timeout)

    async def _command(
        self, command: str, timeout: float | None, until: Callable[[str], bool] | None = None
    ) -> tuple[str, float, list[float]]:
        base = command.split()[0] if command.strip() else ""
        if timeout is None:
            if base in SLOW_FLASH_COMMANDS:
                # Don't shorten a transport that's already more generous
                # (BLE = 15 s); only raise the floor for the slow flash op.
                timeout = max(self._cmd_timeout, SLOW_FLASH_COMMAND_TIMEOUT_S)
            else:
                timeout = self._cmd_timeout

        is_stream_enable = command.startswith("stream ") and command.split()[1] in (
            "on",
            "fast",
            "debug",
            "normal",
            "nn",
            "pcm",
        )
        is_stream_disable = command == "stream off"

        async with self._command_lock:
            was_streaming = self._streaming

            # Pause streaming before ANY command (including stream-enable).
            # Send "stream off" and wait for the device's "OK" acknowledgment.
            # Without this, queued stream lines contaminate command responses
            # and cause garbled data / missed commands.
            if was_streaming:
                await self._send_and_collect("stream off", timeout=self._cmd_timeout, ack=True)
                self._streaming = False

            # Send the actual command and collect response. A stream on/off command's reply
            # ends at its "OK..." line: once a stream starts the device sends a line every
            # 10-50 ms, so the reply never goes quiet for the line timeout and would always
            # time out (the first staging run on hardware, #349).
            try:
                response = await self._send_and_collect(
                    command, timeout, ack=is_stream_enable or is_stream_disable, until=until
                )
                sent_at, line_times = self._last_timing
            except BaseException:
                # A command that times out or fails must not leave the stream paused: the
                # caller may carry on (a clock sync keeps its good samples) and would then
                # record with no data arriving (#394 review).
                if was_streaming and not (is_stream_enable or is_stream_disable):
                    try:
                        await self._resume_stream()
                    except Exception as e:
                        log.warning("stream not restored after %r failed: %s", command, e)
                raise

            # Update streaming state
            if is_stream_enable:
                self._streaming = True
                parts = command.split()
                if len(parts) > 1:
                    self._streaming_mode = parts[1]
            elif is_stream_disable:
                self._streaming = False
            elif was_streaming:
                # Restore the SAME streaming mode, not always "stream on"
                await self._resume_stream()

            return response, sent_at, line_times

    async def _resume_stream(self) -> None:
        """Restart the paused stream and collect its "OK" inside the command lock: a resume
        sent and left would have its late "OK" taken for the next command's pause
        acknowledgement, and that command's reply would carry stream lines and the real one.
        Without an acknowledgement in time the stream still counts as on: the next command
        pauses it first."""
        try:
            await self._send_and_collect(
                f"stream {self._streaming_mode}", timeout=self._cmd_timeout, ack=True
            )
        except TimeoutError:
            log.warning(
                "stream %s resume not acknowledged on %s",
                self._streaming_mode,
                self._transport.address,
            )
        self._streaming = True

    async def get_info(self) -> dict[str, Any]:
        """Get device info as parsed JSON."""
        resp = await self.send_command("json info")
        result = self._parse_json_response(resp)
        return result if isinstance(result, dict) else {"raw": result}

    async def get_settings(self) -> list[dict[str, Any]]:
        """Get all settings as parsed JSON array."""
        resp = await self.send_command("json settings")
        data = self._parse_json_response(resp)
        if isinstance(data, dict):
            settings: list[dict[str, Any]] = data.get("settings", [])
            return settings
        if isinstance(data, list):
            return data
        return []

    async def set_setting(self, name: str, value: Any) -> str:
        return await self.send_command(f"set {name} {value}")

    async def save_settings(self) -> str:
        return await self.send_command("save")

    async def load_settings(self) -> str:
        return await self.send_command("load")

    async def restore_defaults(self) -> str:
        # Firmware accepts the new self-documenting name and the old 'defaults'
        # alias (deprecation-warns on the alias). Send the new name so up-to-
        # date devices stop logging the warning. See firmware #141.
        return await self.send_command("restore_runtime_settings")

    async def set_generator(self, name: str) -> str:
        return await self.send_command(f"gen {name}")

    async def set_effect(self, name: str) -> str:
        return await self.send_command(f"effect {name}")

    async def start_stream(self, mode: str = "on") -> str:
        return await self.send_command(f"stream {mode}")

    async def stop_stream(self) -> str:
        return await self.send_command("stream off")

    def cancel_pending(self) -> None:
        """Signal any pending command to return immediately.

        Called by Device when the transport disconnects unexpectedly, so
        send_command() raises ConnectionError instead of waiting the full
        timeout or returning partial/empty data.
        """
        if self._pending:
            self._cancelled = True
            self._response_buf.clear()
            self._pending = False
            if self._response_timer:
                self._response_timer.cancel()
                self._response_timer = None
            self._response_event.set()

    # ── Internal ──

    async def _raw_send(self, line: str) -> None:
        await self._transport.write_line(line)

    async def _send_and_collect(
        self,
        command: str,
        timeout: float,
        ack: bool = False,
        until: Callable[[str], bool] | None = None,
    ) -> str:
        """Send command and accumulate response lines until a silence gap, or with ``ack``
        until the first line starting "OK" (the stream commands' acknowledgement), or with
        ``until`` until the first line it accepts.

        Raises TimeoutError if the response is not finalized within
        ``timeout`` — i.e. the response_event was never set, regardless of
        whether partial lines arrived. The buffer length is reported in the
        TimeoutError message so callers can distinguish "no reply at all"
        from "reply arrived but never terminated."

        Callers that want best-effort semantics (e.g. cleanup paths that fire
        commands at potentially-disconnected devices) must wrap in try/except.
        Silently swallowing the timeout was the root cause of the "stale
        settings corrupt tests" failure mode — a missed `defaults` reply let
        validation runs proceed against prior-experiment settings.
        """
        self._response_buf.clear()
        self._response_times.clear()
        self._pending = True
        self._cancelled = False
        self._until = until or (_is_ok_line if ack else None)
        self._response_event.clear()

        sent_at = time.time()
        await self._raw_send(command)

        timed_out = False
        try:
            await asyncio.wait_for(self._response_event.wait(), timeout=timeout)
        except TimeoutError:
            timed_out = True

        self._pending = False
        self._until = None

        if self._cancelled:
            self._cancelled = False
            raise ConnectionError("Command cancelled: transport disconnected")

        result = "\n".join(self._response_buf)
        # When the command went out and when each reply line came in: the reply is only
        # finalized after a silence gap (RESPONSE_LINE_TIMEOUT_S), so the return time says
        # nothing about when the device answered (send_command_timed).
        self._last_timing = (sent_at, list(self._response_times))
        self._response_buf.clear()
        self._response_times.clear()

        if timed_out:
            # `result` is the joined str of newline-delimited response lines, so
            # `len(result)` is character count, not raw byte count. Worded
            # accordingly — distinguishes "no reply at all" (0 chars) from
            # "reply arrived but never terminated" (>0 chars).
            log.warning(
                "[FALLBACK] device command %r timed out after %.2fs (got %d response chars) on %s; "
                "raising",
                command,
                timeout,
                len(result),
                self._transport.address,
            )
            raise TimeoutError(
                f"Device command timed out after {timeout:.2f}s: {command!r} "
                f"(partial response: {len(result)} chars)"
            )

        return result

    def _handle_line(self, line: str) -> None:
        """Route an incoming line from the transport."""
        # Firmware alerts first: one interleaved with a command's response is still an alert
        # (it also stays in the response, as before).
        if self._on_alert and ("[ASSERT]" in line or "[FALLBACK]" in line):
            self._on_alert(line)
        # Streaming JSON data - route to subscribers
        if line.startswith("{"):
            if self._on_stream_line and not self._pending:
                self._on_stream_line(line)
                return
            # If we're collecting a command response and the line is JSON,
            # it could be the response itself (e.g., json info, json settings)
            if self._pending:
                self._add_response_line(line)
                return
            # Unsolicited JSON while not collecting - still route to stream
            if self._on_stream_line:
                self._on_stream_line(line)
            return

        # Non-JSON line during command collection
        if self._pending:
            self._add_response_line(line)
            return

        # Unsolicited non-JSON line (log output, etc.)
        if self._on_raw_line:
            self._on_raw_line(line)

    def _add_response_line(self, line: str) -> None:
        """Add a line to the response buffer, resetting the line timeout."""
        self._response_buf.append(line)
        # One arrival time per line of the joined response, even if a transport delivers
        # several lines in one callback.
        self._response_times.extend([time.time()] * (line.count("\n") + 1))
        if self._until is not None and self._until(line):
            # The acknowledgement ends the reply; what follows is the stream.
            if self._response_timer:
                self._response_timer.cancel()
                self._response_timer = None
            self._pending = False
            self._response_event.set()
            return
        # Cancel previous timer
        if self._response_timer:
            self._response_timer.cancel()
        # Set new timer - finalize after silence gap (transport-dependent)
        loop = asyncio.get_running_loop()
        self._response_timer = loop.call_later(
            self._line_timeout,
            self._finalize_response,
        )

    def _finalize_response(self) -> None:
        """Called when no more lines arrive within the timeout window."""
        self._response_timer = None
        self._response_event.set()

    @staticmethod
    def _parse_json_response(text: str) -> Any:
        """Try to parse JSON from a response. Try full text, then each line."""
        text = text.strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        # Try each line individually
        for line in text.split("\n"):
            line = line.strip()
            if line.startswith("{") or line.startswith("["):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
        return {"raw": text}
