"""Per-device test recording session.

Accumulates streaming data (transient events and music states) into buffers
that can be scored against ground truth after the test completes.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .capture import MusicState, SignalFrame, TestData, TransientEvent

log = logging.getLogger(__name__)

# Keys the firmware emits inside the music-stream "m" sub-object that we treat
# as signal values for HybridMetrics-style onset/non-onset analysis. Every key
# listed here must also have a matching Python reference implementation in
# ml-training/analysis/features.py so parity tests can run.
#
# Map: wire_key → server_signal_name. Usually the same; kept as a dict so one
# side can be renamed without touching the other. Iteration order in Python
# 3.7+ preserves insertion order, which keeps signal ordering stable in
# downstream reports.
#
# Flatness is ``rflat``, the raw-magnitude (pre-compressor) flatness the other
# signals here are taken from and the Python reference computes; the debug
# block's ``flat`` is the compressed-magnitude one, kept there for old captures
# (blinky-firmware SerialConsole.cpp, the stream's debug block).
SIGNAL_KEYS: dict[str, str] = {
    "rflat": "flatness",
    "rflux": "raw_flux",
    "cent": "centroid",
    "crest": "crest",
    "roll": "rolloff",
    "hfc": "hfc",
}


@dataclass
class SessionData(TestData):
    """A session's TestData plus every music-stream "m" object the firmware sent, whole, each with
    its time in the coordinates of ``music_states`` (firmware ``ts`` + the clock offset when both
    are there, else the server's receive time; epoch ms). blinky-corpus's MusicState keeps a few
    fields; this keeps the rest (the coupled-rhythm signals: the pattern lock's ``plk``/``plc``/
    ``pln``/``plm``, ``lp``, ``lsup``, ``agr``, ``tq``, ...), so a measurement that needs a field
    no scorer reads yet gets it from the raw capture (test_runner._serialize_raw_capture) without
    another hand-picked list here. The firmware's own ``ts`` stays inside each object."""

    music_stream: list[tuple[float, dict[str, Any]]] = field(default_factory=list)


class TestSession:
    """Records streaming data from a device during a test.

    Attach to a Device via Device.start_test_session(). The device routes
    tagged stream messages to ingest(). Call stop_recording() to freeze
    the data into a TestData snapshot for scoring.
    """

    def __init__(self) -> None:
        self._recording = False
        self._start_time: float = 0.0
        self._transients: list[TransientEvent] = []
        self._music_states: list[MusicState] = []
        self._signal_frames: list[SignalFrame] = []
        self._music_stream: list[tuple[float, dict[str, Any]]] = []
        self._clock_offset: float | None = None  # server_epoch_ms - firmware_millis

    @property
    def recording(self) -> bool:
        return self._recording

    def set_clock_offset(self, offset_ms: float) -> None:
        """Set firmware-to-server clock offset from a sync measurement.

        When set, transient timestamps use firmware millis() + offset
        instead of server time.time(), reducing serial transport jitter.
        """
        self._clock_offset = offset_ms

    def start_recording(self) -> None:
        """Begin recording. Clears any previous data."""
        self._recording = True
        self._start_time = time.time() * 1000  # epoch ms
        self._transients.clear()
        self._music_states.clear()
        self._signal_frames.clear()
        self._music_stream.clear()

    def stop_recording(self) -> SessionData:
        """Stop recording and return a frozen snapshot."""
        self._recording = False
        duration = time.time() * 1000 - self._start_time
        return SessionData(
            duration=duration,
            start_time=self._start_time,
            transients=list(self._transients),
            music_states=list(self._music_states),
            signal_frames=list(self._signal_frames),
            music_stream=list(self._music_stream),
        )

    def ingest(self, msg_type: str, data: dict[str, Any]) -> None:
        """Ingest a tagged stream message from the device.

        Called by Device._route_stream_line for each stream message while
        this session is active.

        Args:
            msg_type: Message type tag ("transient", "audio", etc.)
            data: The raw JSON data dict from the device stream
        """
        if not self._recording:
            return

        now_ms = time.time() * 1000

        if msg_type == "transient":
            # Prefer firmware timestamps when clock offset is available —
            # firmware millis() + offset eliminates serial transport jitter
            # (~2-10ms). Falls back to server system clock otherwise.
            fw_ts = data.get("timestampMs")
            if fw_ts is not None and self._clock_offset is not None:
                ts_ms = fw_ts + self._clock_offset
            else:
                ts_ms = now_ms
            self._transients.append(
                TransientEvent(
                    timestamp_ms=ts_ms,
                    type="onset",
                    strength=data.get("strength", 0.0),
                    held_ms=data.get("heldMs"),
                    # T1.4/T1.5: optional diagnostics (b145+ firmware only).
                    # Gracefully None for older firmware.
                    gate_mask=data.get("gateMask"),
                    features=data.get("features"),
                )
            )
        elif msg_type == "audio":
            # Music state is in the "m" sub-object of the audio stream
            m = data.get("m")
            if m is None:
                return
            # Prefer firmware ts (b134+) for the same coordinate-system reason
            # as signal_frames below.
            fw_ts = m.get("ts")
            if fw_ts is not None and self._clock_offset is not None:
                music_ts_ms = fw_ts + self._clock_offset
            else:
                music_ts_ms = now_ms
            self._music_states.append(
                MusicState(
                    timestamp_ms=music_ts_ms,
                    active=bool(m.get("a", 0)),
                    confidence=m.get("str", 0.0),  # rhythm strength as confidence
                    plp_pulse=m.get("pp", None),  # PLP pulse value
                    plp_period=m.get("per", None),  # ACF period in frames (for autocorr lag)
                    reliability=m.get("rel", None),  # per-bin epoch consistency (debug)
                    nn_agreement=m.get("nna", None),  # flux/NN fold agreement (debug)
                )
            )
            # The whole object as sent (SessionData.music_stream): the parsed dict is kept, not
            # copied, so this costs a reference per frame.
            self._music_stream.append((music_ts_ms, m))
            # Phase 2a: generic signal capture. A frame counts as "streaming
            # signals" if ALL configured keys are present — partial frames
            # (only some fields) would bias missing signals' means toward 0
            # and corrupt per-signal gap comparisons. The firmware's debug
            # block always emits all of rflat+rflux+cent+crest+roll+hfc
            # together (or none of them).
            if all(wire_key in m for wire_key in SIGNAL_KEYS):
                values = {name: float(m[wire_key]) for wire_key, name in SIGNAL_KEYS.items()}
                # Prefer firmware-emitted `ts` (b134+). Converting firmware
                # millis via clock_offset puts signal_frames in the same
                # coordinate system as transients, which is what scoring's
                # audio_latency_ms correction was calibrated against. Without
                # this, USB receive jitter (~2-10 ms) blurs onset/non-onset
                # classification and can swap sign on the per-run Cohen's d.
                fw_ts = m.get("ts")
                if fw_ts is not None and self._clock_offset is not None:
                    ts_ms = fw_ts + self._clock_offset
                else:
                    ts_ms = now_ms
                if not self._signal_frames:
                    log.info(
                        "First signal frame captured: ts=%s %s",
                        "fw" if fw_ts is not None else "wall",
                        ", ".join(f"{k}={v:.3f}" for k, v in values.items()),
                    )
                self._signal_frames.append(
                    SignalFrame(
                        timestamp_ms=ts_ms,
                        # m["nn"] in the music stream is the raw NN activation,
                        # not the 0/1 loaded flag (that lives in the separate
                        # NN-diagnostic stream).
                        activation=float(m.get("nn", 0.0)),
                        values=values,
                    )
                )
