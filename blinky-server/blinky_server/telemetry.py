"""Telemetry: Prometheus metrics at ``/metrics`` and OpenTelemetry traces over OTLP.

On the test box both go to the central LGTM stack (Josh-Wentworth/observability)
through the box's Alloy agent (scripts/testbox/alloy/testbox.alloy). Alloy scrapes
``/metrics`` on loopback and receives OTLP on 127.0.0.1:4318, then pushes to Prometheus and Tempo.

- **Metrics** are read at scrape time. Device health comes from the last ``json info`` each
  device answered (the liveness ping already asks, so scraping adds no device traffic). Flash,
  workflow, step and staging metrics are recorded where those things finish.
- **Traces**: a span per durable workflow and per step (``work/durable.py``), per flash job
  (``device/manager.py``) and per HTTP request. Off unless ``OTEL_EXPORTER_OTLP_ENDPOINT`` is
  set; the server logs which it is at startup.
- **Logs** written inside a span end with `` trace_id=<32 hex>``, which Alloy lifts into Loki
  structured metadata so Grafana can jump from a log line to its trace.

Labels stay low-cardinality: device serials (a handful), workflow and step names (a fixed set),
transports and outcomes. Never job ids or SHAs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from opentelemetry import trace
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from prometheus_client.core import REGISTRY, GaugeMetricFamily
from prometheus_client.registry import Collector

log = logging.getLogger(__name__)

tracer = trace.get_tracer("blinky_server")

# -- metrics recorded where things finish ------------------------------------------------------

FLASH_JOBS = Counter(
    "blinky_flash_jobs_total",
    "Flash jobs that reached a terminal state.",
    ["transport", "state", "source"],
)
FLASH_SECONDS = Histogram(
    "blinky_flash_duration_seconds",
    "Flash job wall time, start to terminal state.",
    ["transport", "state"],
    buckets=(10, 20, 30, 45, 60, 90, 120, 180, 300, 600),
)
WORKFLOWS = Counter(
    "blinky_workflow_runs_total",
    "Durable workflow runs that ended, by outcome (a run cut off by a drain resumes later).",
    ["workflow", "outcome"],
)
STEP_SECONDS = Histogram(
    "blinky_step_duration_seconds",
    "Durable step wall time, by outcome. A replayed step returns its record almost at once.",
    ["step", "outcome"],
    buckets=(0.1, 0.5, 1, 5, 15, 30, 60, 120, 300, 900, 1800),
)
STAGING_LAST_RUN = Gauge(
    "blinky_staging_last_run_timestamp_seconds", "When the last staging suite report was written."
)
STAGING_LAST_PASSED = Gauge(
    "blinky_staging_last_passed", "1 if the last staging suite passed, else 0."
)
STAGING_CHECK = Gauge(
    "blinky_staging_check_passed",
    "Each check of the last staging suite, per device: 1 passed, 0 failed.",
    ["device", "section", "check"],
)

# The strict rules (testing/strict_rules.py): non-blocking warnings until the owner makes each
# one blocking. Per rule and the kind of run that measured it last (hardware-checks, quality,
# dev); a rule with no data in that run has no sample.
STRICT_PASS = Gauge(
    "blinky_strict_rule_pass",
    "Each strict rule in the last run of its source: 1 passed, 0 warned or failed.",
    ["rule", "source"],
)
STRICT_WORST = Gauge(
    "blinky_strict_rule_worst",
    "Each strict rule's worst measured value in the last run of its source (its unit).",
    ["rule", "source"],
)
STRICT_BLOCKING = Gauge(
    "blinky_strict_rule_blocking", "1 if the rule blocks (mode block), 0 if it warns.", ["rule"]
)
STRICT_STREAK = Gauge(
    "blinky_strict_rule_streak",
    "Distinct firmware builds in a row on which the rule passed (readiness).",
    ["rule"],
)
STRICT_READY = Gauge(
    "blinky_strict_rule_ready",
    "1 once the rule has passed on enough builds in a row to be made blocking.",
    ["rule"],
)


def record_strict(source: str, strict: dict[str, Any]) -> None:
    """A run's strict section (strict_rules.report): its rules' gauges for ``source``."""
    for r in strict.get("rules") or []:
        labels = (r["rule"], source)
        STRICT_BLOCKING.labels(r["rule"]).set(1 if r["mode"] == "block" else 0)
        if r["status"] == "no data":
            for g in (STRICT_PASS, STRICT_WORST):
                with contextlib.suppress(KeyError):
                    g.remove(*labels)
            continue
        STRICT_PASS.labels(*labels).set(1 if r["status"] == "pass" else 0)
        STRICT_WORST.labels(*labels).set(float(r["worst"]))


# The chip's detection latency against the rig's calibration (testing/detection_latency.py):
# per device and the kind of run that measured it last; no sample when no track counted.
DETECTION_LATENCY = Gauge(
    "blinky_detection_latency_offset_ms",
    "Median over the last run's tracks of lagCheckMs - lagMs: how much later (+) the chip "
    "detected than the rig's calibrated path (audio_player.AUDIO_PATH_MS) assumes.",
    ["device", "source"],
)
DETECTION_LATENCY_TRACKS = Gauge(
    "blinky_detection_latency_tracks",
    "Tracks the last run's detection latency median counted (kickR50 >= 0.5, lag measured).",
    ["device", "source"],
)


def record_detection_latency(source: str, latency: dict[str, Any]) -> None:
    """detection_latency.summarize over a run: each device's median and how many counted."""
    for device, d in latency.items():
        DETECTION_LATENCY_TRACKS.labels(device, source).set(int(d.get("counted") or 0))
        if d.get("median_ms") is None:
            with contextlib.suppress(KeyError):
                DETECTION_LATENCY.remove(device, source)
            continue
        DETECTION_LATENCY.labels(device, source).set(float(d["median_ms"]))


def record_streaks(ready: dict[str, Any]) -> None:
    """strict_rules.readiness: each rule's streak and readiness."""
    for rule, r in ready.items():
        STRICT_BLOCKING.labels(rule).set(1 if r["mode"] == "block" else 0)
        STRICT_STREAK.labels(rule).set(r["streak"])
        STRICT_READY.labels(rule).set(1 if r["ready"] else 0)


def restore_strict() -> None:
    """At startup: the streaks from the run record, so a restart doesn't zero them."""
    from .testing import strict_rules

    try:
        record_streaks(strict_rules.readiness())
    except (OSError, ValueError, KeyError) as e:
        log.warning("strict rule metrics not restored: %s", e)


def record_flash(job: Any) -> None:
    """A terminal FlashJob (manager's audit writer calls this once per job)."""
    transport = job.transport.value if job.transport else "none"
    state = job.state.value
    FLASH_JOBS.labels(
        transport, state, "auto_recovery" if job.is_auto_recovery else "operator"
    ).inc()
    if job.finished_at:  # from creation: pre-write failures and preparation count too
        FLASH_SECONDS.labels(transport, state).observe(job.finished_at - job.created_at)


def record_staging(report: dict[str, Any], written_at: float | None = None) -> None:
    """The staging suite's report, as written. Replaces the previous run's check gauges."""
    STAGING_LAST_RUN.set(time.time() if written_at is None else written_at)
    STAGING_LAST_PASSED.set(1 if report.get("passed") else 0)
    STAGING_CHECK.clear()
    for section in ("health", "music", "final"):
        for device, checks in (report.get(section) or {}).items():
            for name, c in (checks or {}).items():
                if isinstance(c, dict) and "pass" in c:
                    STAGING_CHECK.labels(device, section, name).set(1 if c["pass"] else 0)
    val = report.get("validation") or {}
    if "pass" in val:
        for device in report.get("devices", []):
            STAGING_CHECK.labels(device, "validation", "played").set(1 if val["pass"] else 0)
    dep = report.get("deploy") or {}
    if "pass" in dep:
        for device in report.get("devices", []):
            STAGING_CHECK.labels(device, "deploy", "deploy").set(1 if dep["pass"] else 0)
    if report.get("detection_latency"):  # also set by the run's strict step; this restores it
        record_detection_latency("quality", report["detection_latency"])


def restore_staging(reports_dir: Path) -> None:
    """At startup: the newest report on disk sets the staging gauges, with its write time, so
    a restart doesn't make the last suite look failed (or never run) until the next one."""
    reports = sorted(reports_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
    if not reports:
        return
    newest = reports[-1]
    try:
        report = json.loads(newest.read_text())
    except (OSError, ValueError) as e:
        log.warning("staging metrics not restored from %s: %s", newest, e)
        return
    record_staging(report, written_at=newest.stat().st_mtime)


# -- device health, read at scrape time --------------------------------------------------------

# json info field -> (metric suffix, help, scale)
_INFO_FIELDS: tuple[tuple[str, str, str, float], ...] = (
    ("fps", "fps", "Frames per second over the firmware's last closed 5 s window.", 1.0),
    ("maxFrameMs", "max_frame_ms", "Longest frame in the last closed 5 s window, ms.", 1.0),
    ("minFrameMs", "min_frame_ms", "Shortest frame in the last closed 5 s window, ms.", 1.0),
    ("audioOverruns", "audio_overruns", "Mic buffer overruns since boot.", 1.0),
    ("audioSamplesLost", "audio_samples_lost", "Mic samples lost since boot.", 1.0),
    ("millis", "uptime_seconds", "Device uptime.", 0.001),
    ("heapUsed", "heap_used_bytes", "Heap in use.", 1.0),
    ("loopStackFree", "loop_stack_free_bytes", "Least free loop-task stack ever seen.", 1.0),
    ("onsetUs", "onset_us", "Onset path time per frame, µs.", 1.0),
    ("onsetMaxUs", "onset_max_us", "Longest onset path time per frame, µs.", 1.0),
    # The whole audio frame (blinky-firmware#190): the mic read per update, the spectral front
    # end and one spectral frame end to end, mean / max over the last closed 5 s window.
    ("micUs", "mic_us", "Mic read time per audio update, µs.", 1.0),
    ("spectralUs", "spectral_us", "Spectral front end time per frame, µs.", 1.0),
    ("frameUs", "audio_frame_us", "One spectral frame end to end, µs.", 1.0),
    ("frameMaxUs", "audio_frame_max_us", "Longest spectral frame end to end, µs.", 1.0),
    ("acfSliceUs", "acf_slice_us", "Tempo work per spectral frame, µs.", 1.0),
    # The frame clock (blinky-firmware#187): repeated frames since boot, the renderer's work per
    # frame, the render lead, and the clock's two faults (null without the clock).
    ("framesLate", "frames_late", "Frame-clock slots with no new frame since boot.", 1.0),
    ("renderMaxUs", "render_max_us", "Longest render + show() in the last closed window, µs.", 1.0),
    ("renderLeadUs", "render_lead_us", "Frame clock render lead, µs.", 1.0),
    (
        "pastSlotWakes",
        "past_slot_wakes",
        "Renders moved past a slot already gone, since boot.",
        1.0,
    ),
    ("clockWaitTimeouts", "clock_wait_timeouts", "Frame clock render waits that timed out.", 1.0),
    # The ESP32-S3's PSRAM heap (blinky-firmware#188).
    ("psramUsed", "psram_used_bytes", "PSRAM heap in use.", 1.0),
)


class FleetCollector(Collector):
    """Per-device gauges from the fleet's state and each device's last ``json info``."""

    def __init__(self, get_devices: Callable[[], list[Any]]) -> None:
        self._get_devices = get_devices

    def collect(self) -> Iterator[GaugeMetricFamily]:
        up = GaugeMetricFamily(
            "blinky_device_up", "1 if the server holds a working connection.", labels=["device"]
        )
        info = GaugeMetricFamily(
            "blinky_device_info",
            "Constant 1, carrying the device's identity as labels.",
            labels=["device", "device_type", "version", "platform", "transport", "state"],
        )
        info_age = GaugeMetricFamily(
            "blinky_device_info_age_seconds",
            "Seconds since the device last answered json info.",
            labels=["device"],
        )
        fields = {
            key: GaugeMetricFamily(f"blinky_device_{suffix}", help_, labels=["device"])
            for key, suffix, help_, _ in _INFO_FIELDS
        }
        # Per core and per task (blinky-firmware#188, ESP32-S3): json info cpuLoad [core0, core1]
        # and taskCpu {name: percent of one core}, each over the firmware's last 5 s window.
        cpu = GaugeMetricFamily(
            "blinky_device_cpu_load_percent",
            "Busy share of each core over the firmware's last 5 s window.",
            labels=["device", "core"],
        )
        task_cpu = GaugeMetricFamily(
            "blinky_device_task_cpu_percent",
            "The busiest tasks' share of one core over the firmware's last 5 s window.",
            labels=["device", "task"],
        )
        now = time.monotonic()
        for d in self._get_devices():
            state = getattr(d.state, "value", str(d.state))
            up.add_metric([d.id], 1.0 if state == "connected" else 0.0)
            info.add_metric(
                [
                    d.id,
                    d.device_type or "",
                    d.version or "",
                    d.platform or "",
                    getattr(d.transport, "transport_type", "") or "",
                    state,
                ],
                1.0,
            )
            last = getattr(d, "last_info", None)
            at = getattr(d, "last_info_at", None)
            if at is not None:
                info_age.add_metric([d.id], now - at)
            if not last:
                continue
            for key, _suffix, _help, scale in _INFO_FIELDS:
                v = last.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    fields[key].add_metric([d.id], float(v) * scale)
            loads = last.get("cpuLoad")
            if isinstance(loads, list):
                for core, v in enumerate(loads):
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        cpu.add_metric([d.id, str(core)], float(v))
            tasks = last.get("taskCpu")
            if isinstance(tasks, dict):
                for name, v in tasks.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        task_cpu.add_metric([d.id, str(name)], float(v))
        yield up
        yield info
        yield info_age
        yield from fields.values()
        yield cpu
        yield task_cpu


_fleet_collector: FleetCollector | None = None


def register_fleet(get_devices: Callable[[], list[Any]]) -> None:
    """Expose the fleet's devices at /metrics (once per process)."""
    global _fleet_collector
    if _fleet_collector is not None:
        REGISTRY.unregister(_fleet_collector)
    _fleet_collector = FleetCollector(get_devices)
    REGISTRY.register(_fleet_collector)


# -- the box's mode and the hardware queue behind it (testing/box_mode.py) ---------------------


class BoxCollector(Collector):
    """``blinky_box_mode{mode}`` (1 for the mode the box is in), and the work waiting for the
    box (behind dev mode, or for its turn in queue mode): ``blinky_hw_queue_depth`` and
    ``blinky_hw_queue_oldest_seconds`` (0 when none).
    A switch to dev still waiting for its suite counts as queue (it is, until the suite ends)."""

    def collect(self) -> Iterator[GaugeMetricFamily]:
        from .testing import box_mode

        try:
            st = box_mode.snapshot()
        except OSError as e:  # the data dir; never fail a scrape over it
            log.warning("box mode metrics: %s", e)
            return
        mode = GaugeMetricFamily(
            "blinky_box_mode",
            "1 for the test box's mode (queue: runners submit; dev: dev builds, runners hold).",
            labels=["mode"],
        )
        for m in box_mode.MODES:
            mode.add_metric([m], 1.0 if st["mode"] == m else 0.0)
        waiting = st["waiting"]
        depth = GaugeMetricFamily(
            "blinky_hw_queue_depth", "Hardware runs waiting for the box (dev mode, or their turn)."
        )
        depth.add_metric([], float(len(waiting)))
        oldest = GaugeMetricFamily(
            "blinky_hw_queue_oldest_seconds",
            "How long the oldest hardware run has waited for the box (0: none waiting).",
        )
        since = [float(i.get("since") or 0.0) for i in waiting]
        oldest.add_metric([], max(0.0, time.time() - min(since)) if since else 0.0)
        yield mode
        yield depth
        yield oldest


REGISTRY.register(BoxCollector())


def metrics_body() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


# -- traces ------------------------------------------------------------------------------------


def init_tracing(staging: bool) -> bool:
    """Install the OTLP tracer provider if ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set. True if on.

    The exporter reads the endpoint (and any OTEL_* settings) from the environment, so the unit
    file is the one place it's configured. Unset, spans are no-ops and the server says so."""
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        log.info("Tracing off: OTEL_EXPORTER_OTLP_ENDPOINT is not set")
        return False
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create(
        {
            "service.name": "blinky-server",
            "service.namespace": "blinky",
            "deployment.environment": "test" if staging else "prod",
            "host.name": socket.gethostname(),
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    log.info("Tracing on: OTLP to %s", endpoint)
    return True


def shutdown_tracing() -> None:
    """Flush buffered spans (the drain is over by the time this runs)."""
    provider = trace.get_tracer_provider()
    shutdown = getattr(provider, "shutdown", None)
    if shutdown is not None:
        shutdown()


class TraceIdFilter(logging.Filter):
    """Adds ``record.trace_ctx``: `` trace_id=<hex>`` inside a recording span, else ""."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = trace.get_current_span().get_span_context()
        record.trace_ctx = f" trace_id={ctx.trace_id:032x}" if ctx.is_valid else ""
        return True
