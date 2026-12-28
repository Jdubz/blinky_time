"""A test session's recording: the buffers a run's capture holds (TestSession), scored by the C++
scorer (scorer.py). Plain data, no scoring: the fields are the music and transient streams' as the
firmware sends them."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TransientEvent:
    timestamp_ms: float  # when the chip heard it
    type: str
    strength: float
    # How much later the chip confirmed and sent it (blinky-firmware#615 on; None before).
    held_ms: int | None = None
    # Per-firing diagnostics (b145+ firmware; None before): the gates that nearly suppressed it
    # (0x01 bass gate, 0x02 pattern bias, 0x04 crest, 0x08 beat grid) and a feature snapshot.
    gate_mask: int | None = None
    features: dict[str, float] | None = None


@dataclass
class SignalFrame:
    """One frame of streamed signal values (test_session.SIGNAL_KEYS: name -> value) and the NN's
    raw onset activation."""

    timestamp_ms: float
    activation: float
    values: dict[str, float]


@dataclass
class MusicState:
    timestamp_ms: float
    active: bool
    confidence: float
    plp_pulse: float | None = None
    plp_period: int | None = None  # the ACF period in analysis frames (62.5 Hz)
    reliability: float | None = None  # per-bin epoch consistency (debug stream only)
    nn_agreement: float | None = None  # flux/NN fold agreement (debug stream only)


@dataclass
class TestData:
    """Raw recording buffers from a test session (epoch ms)."""

    __test__ = False  # not a pytest test class

    duration: float  # ms
    start_time: float  # ms (epoch)
    transients: list[TransientEvent] = field(default_factory=list)
    music_states: list[MusicState] = field(default_factory=list)
    signal_frames: list[SignalFrame] = field(default_factory=list)
