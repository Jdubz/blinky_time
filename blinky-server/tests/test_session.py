"""Tests for TestSession recording and Device integration."""

from __future__ import annotations

import json
import time

from blinky_server.device.device import Device
from blinky_server.testing.test_runner import _serialize_raw_capture
from blinky_server.testing.test_session import TestSession

from .mock_transport import MockTransport


def test_empty_session() -> None:
    """Stop recording with no data ingested."""
    session = TestSession()
    session.start_recording()
    result = session.stop_recording()
    assert result.transients == []
    assert result.music_states == []
    assert result.duration >= 0
    assert result.start_time > 0


def test_ingest_transient() -> None:
    """Transient events are captured with system clock timestamps."""
    session = TestSession()
    session.start_recording()
    session.ingest("transient", {"timestampMs": 1000.0, "strength": 0.85})
    session.ingest("transient", {"timestampMs": 1500.0, "strength": 0.60})
    result = session.stop_recording()
    assert len(result.transients) == 2
    # Timestamps use system clock (epoch ms), NOT firmware's device uptime
    assert result.transients[0].timestamp_ms > 1_000_000_000_000  # epoch ms
    assert result.transients[0].strength == 0.85
    assert result.transients[0].type == "onset"
    assert result.transients[1].timestamp_ms >= result.transients[0].timestamp_ms


def test_held_onset_keeps_its_delay() -> None:
    """timestampMs is when the onset was heard; heldMs, the delay until the chip sent it, is kept
    in the capture beside it (absent from firmware that doesn't send it)."""
    session = TestSession()
    session.set_clock_offset(1_000_000.0)
    session.start_recording()
    session.ingest("transient", {"timestampMs": 1000, "heldMs": 32, "strength": 0.5})
    session.ingest("transient", {"timestampMs": 1100, "heldMs": 0, "strength": 0.6})
    session.ingest("transient", {"timestampMs": 1200, "strength": 0.7})
    out = _serialize_raw_capture(session.stop_recording(), 1_000_000.0, None)["transients"]
    assert out == [
        {"t": 1.0, "strength": 0.5, "heldMs": 32},
        {"t": 1.1, "strength": 0.6, "heldMs": 0},
        {"t": 1.2, "strength": 0.7},
    ]


def test_ingest_audio_music_state() -> None:
    """Music state from audio stream is captured."""
    session = TestSession()
    session.start_recording()
    session.ingest(
        "audio",
        {
            "a": {"l": 0.5},
            "m": {"a": 1, "bpm": 120.0, "ph": 0.25, "pp": 0.8, "str": 0.7, "nn": 0.5, "per": 33},
        },
    )
    result = session.stop_recording()
    assert len(result.music_states) == 1
    ms = result.music_states[0]
    assert ms.active is True
    assert ms.plp_pulse == 0.8
    assert ms.confidence == 0.7
    assert ms.plp_period == 33
    assert ms.timestamp_ms > 0


def test_ingest_audio_without_music() -> None:
    """Audio stream without 'm' key is ignored (no music state)."""
    session = TestSession()
    session.start_recording()
    session.ingest("audio", {"a": {"l": 0.3}})
    result = session.stop_recording()
    assert len(result.music_states) == 0


def test_not_recording_ignores_data() -> None:
    """Data ingested before start or after stop is dropped."""
    session = TestSession()
    session.ingest("transient", {"timestampMs": 100.0, "strength": 1.0})
    session.start_recording()
    session.ingest("transient", {"timestampMs": 200.0, "strength": 0.5})
    result = session.stop_recording()
    assert len(result.transients) == 1
    # After stop, new data is dropped
    session.ingest("transient", {"timestampMs": 300.0, "strength": 0.9})
    assert session.recording is False


def test_start_clears_previous() -> None:
    """Starting a new recording clears data from the previous one."""
    session = TestSession()
    session.start_recording()
    session.ingest("transient", {"timestampMs": 100.0, "strength": 1.0})
    session.stop_recording()
    session.start_recording()
    result = session.stop_recording()
    assert len(result.transients) == 0


def test_battery_and_status_ignored() -> None:
    """Non-audio, non-transient messages don't create data."""
    session = TestSession()
    session.start_recording()
    session.ingest("battery", {"b": {"v": 3.8, "p": 72}})
    session.ingest("status", {"type": "STATUS", "free": 1024})
    session.ingest("data", {"foo": "bar"})
    result = session.stop_recording()
    assert len(result.transients) == 0
    assert len(result.music_states) == 0


def test_device_routes_to_test_session() -> None:
    """Device._route_stream_line forwards data to attached test session."""
    transport = MockTransport()
    device = Device(
        device_id="test_device_123",
        port="/dev/ttyACM0",
        platform="nrf52840",
        transport=transport,
    )
    session = device.start_test_session()
    session.start_recording()

    # Simulate a transient event arriving on the stream
    transient_json = json.dumps({"type": "TRANSIENT", "timestampMs": 500.0, "strength": 0.9})
    device._route_stream_line(transient_json)

    # Simulate an audio frame with music state
    audio_json = json.dumps(
        {
            "a": {"l": 0.5},
            "m": {"a": 1, "bpm": 128.0, "ph": 0.5, "pp": 0.6, "str": 0.8, "nn": 0.3, "per": 31},
        }
    )
    device._route_stream_line(audio_json)

    result = session.stop_recording()
    assert len(result.transients) == 1
    assert result.transients[0].strength == 0.9
    assert len(result.music_states) == 1
    assert result.music_states[0].plp_pulse == 0.6


def test_device_stop_test_session() -> None:
    """After stopping test session, data is no longer captured."""
    transport = MockTransport()
    device = Device(
        device_id="test_device_456",
        port="/dev/ttyACM1",
        platform="nrf52840",
        transport=transport,
    )
    session = device.start_test_session()
    session.start_recording()

    device._route_stream_line(
        json.dumps({"type": "TRANSIENT", "timestampMs": 100.0, "strength": 0.5})
    )
    device.stop_test_session()

    # This should not be captured (session detached)
    device._route_stream_line(
        json.dumps({"type": "TRANSIENT", "timestampMs": 200.0, "strength": 0.8})
    )

    result = session.stop_recording()
    assert len(result.transients) == 1


def test_duration_tracks_wall_time() -> None:
    """Duration should approximate wall clock time between start and stop."""
    session = TestSession()
    session.start_recording()
    time.sleep(0.05)  # 50ms
    result = session.stop_recording()
    assert result.duration >= 40  # at least 40ms (allow for scheduling)
    assert result.duration < 500  # but not unreasonably long


def _full_music_frame(**overrides: float) -> dict[str, float]:
    """Return a complete "m" block with every SIGNAL_KEYS wire-key present."""
    from blinky_server.testing.test_session import SIGNAL_KEYS

    base = {k: 0.1 for k in SIGNAL_KEYS}
    base.update({"a": 1, "bpm": 120.0, "ph": 0.25, "pp": 0.5, "str": 0.6, "nn": 0.2, "per": 33})
    base.update(overrides)
    return base


def test_signal_frame_captured_when_all_keys_present() -> None:
    """All SIGNAL_KEYS wire fields present → one signal_frame with server names."""
    session = TestSession()
    session.start_recording()
    m = _full_music_frame(rflat=0.42, rflux=0.11, cent=20.0, crest=5.0, roll=30.0, hfc=7.5)
    m["flat"] = 0.99  # the compressed-magnitude flatness: not the signal (#130 review)
    session.ingest("audio", {"a": {"l": 0.5}, "m": m})
    result = session.stop_recording()
    assert len(result.signal_frames) == 1
    frame = result.signal_frames[0]
    # Wire-key → server-name translation (see SIGNAL_KEYS dict): the raw flatness.
    assert frame.values["flatness"] == 0.42
    assert frame.values["raw_flux"] == 0.11
    assert frame.values["centroid"] == 20.0
    assert frame.values["crest"] == 5.0
    assert frame.values["rolloff"] == 30.0
    assert frame.values["hfc"] == 7.5
    # Activation comes from the separate "nn" field in the stream, not values.
    assert frame.activation == 0.2


def test_signal_frame_dropped_when_key_missing() -> None:
    """Partial "m" block (missing one SIGNAL_KEYS wire-key) → no signal_frame.

    Dropping rather than filling with 0 prevents missing-signal means from
    being pulled toward zero, which would corrupt onset/non-onset Cohen's d.
    """
    session = TestSession()
    session.start_recording()
    m = _full_music_frame()
    del m["crest"]  # partial frame
    session.ingest("audio", {"a": {"l": 0.5}, "m": m})
    result = session.stop_recording()
    assert len(result.signal_frames) == 0
    # Music state itself should still be recorded (signal_frame is additive).
    assert len(result.music_states) == 1


def test_signal_frame_uses_firmware_ts_when_offset_set() -> None:
    """Clock offset converts firmware ts → server epoch ms for signal frames."""
    session = TestSession()
    session.set_clock_offset(1_700_000_000_000.0)  # arbitrary server-side epoch base
    session.start_recording()
    m = _full_music_frame(ts=5000.0)  # firmware uptime 5s
    session.ingest("audio", {"a": {"l": 0.5}, "m": m})
    result = session.stop_recording()
    assert len(result.signal_frames) == 1
    # fw_ts + offset = 5000 + 1.7e12
    assert result.signal_frames[0].timestamp_ms == 1_700_000_005_000.0


def test_music_stream_keeps_every_m_object_whole() -> None:
    """Every "m" object is kept as sent (SessionData.music_stream), with its time on the clock
    music_states use: the coupled-rhythm fields no scorer reads (plk, plc, pln, plm, ...) too."""
    session = TestSession()
    session.set_clock_offset(1_700_000_000_000.0)
    session.start_recording()
    m = {"ts": 5000, "a": 1, "plk": 1, "plc": [3, 4], "pln": 7.5, "plm": 2, "lp": None, "tq": 0.4}
    session.ingest("audio", {"a": {"l": 0.5}, "m": m})
    session.ingest("audio", {"a": {"l": 0.5}})  # no "m": nothing kept
    result = session.stop_recording()
    assert result.music_stream == [(1_700_000_005_000.0, m)]
    assert result.music_states[0].timestamp_ms == result.music_stream[0][0]
    session.start_recording()  # a new recording starts empty
    assert session.stop_recording().music_stream == []


def test_raw_capture_carries_the_music_stream_in_columns() -> None:
    """The raw capture's ``music``: from audio start on, ``t`` in s from it, one column per key
    any object carried, None where an object lacked it, values as sent."""
    from blinky_server.testing import test_runner
    from blinky_server.testing.test_session import SessionData

    stream = [
        (900.0, {"ts": 1, "plk": 0}),  # before audio start: left out, as the other frames
        (1000.0, {"ts": 2, "plk": 0, "pln": None}),
        (1016.0, {"ts": 18, "plk": 1, "pln": 3.5, "plc": [3, 3]}),
    ]
    data = SessionData(duration=200.0, start_time=900.0, music_stream=stream)
    out = test_runner._serialize_raw_capture(data, 1000.0, None)
    assert out["music"]["t"] == [0.0, 0.016]
    assert out["music"]["fields"] == {
        "ts": [2, 18],
        "plk": [0, 1],
        "pln": [None, 3.5],
        "plc": [None, [3, 3]],
    }
    json.dumps(out)  # serialisable as written to the capture file


def test_raw_capture_carries_the_shadow_record_beside_its_cycle_record() -> None:
    """The pattern lock's shadow record (pls, blinky-firmware plan 5.3i) reaches the raw capture
    as any "m" field does: its own column, the value as sent, on its record's line; None on the
    lines without one."""
    from blinky_server.testing import test_runner
    from blinky_server.testing.test_session import SessionData

    plr = [3, 5, 640, 32768, 2048000, 1, 31, "01010101", 33, "0100000000", 1]
    pls = [3, 640, 32768, 2048000, 7, 1, 31, "01010101", 31, "01000000", 31, "01010101", 31,
           "01010101", 0, "", 0, "", 510, 635, 0, [6, 1, 200, 2, 3, -1]]  # fmt: skip
    stream = [
        (1000.0, {"ts": 2, "sf": 639}),
        (1016.0, {"ts": 18, "sf": 641, "plr": plr, "pls": pls}),
        (1032.0, {"ts": 34, "sf": 642}),
    ]
    data = SessionData(duration=200.0, start_time=1000.0, music_stream=stream)
    out = test_runner._serialize_raw_capture(data, 1000.0, None)
    assert out["music"]["fields"]["pls"] == [None, pls, None]
    assert out["music"]["fields"]["plr"] == [None, plr, None]
    assert json.loads(json.dumps(out))["music"]["fields"]["pls"][1] == pls


def test_settle_filter_keeps_the_music_stream_after_the_cutoff() -> None:
    from blinky_server.testing import test_runner
    from blinky_server.testing.test_session import SessionData

    data = SessionData(
        duration=20_000.0,
        start_time=0.0,
        music_stream=[(1000.0, {"ts": 1}), (13_000.0, {"ts": 2})],
    )
    out = test_runner._apply_settle_filter(data, 12_000.0)
    assert isinstance(out, SessionData)
    assert out.music_stream == [(13_000.0, {"ts": 2})]
