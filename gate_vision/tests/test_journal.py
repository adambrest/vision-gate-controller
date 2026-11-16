from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.journal import GateJournal, format_duration
from app.models import GatePosition, GateTarget, Observation, Operation
from app.mqtt_cover import MqttCover


T0 = datetime(2026, 11, 16, 2, 13, 0, tzinfo=UTC)
OPEN = GatePosition.OPEN
CLOSED = GatePosition.CLOSED
PARTIAL = GatePosition.PARTIALLY_OPEN


class Feed:
    """Drives a journal one camera frame at a time, like the camera loop."""

    def __init__(self, journal: GateJournal) -> None:
        self.journal = journal
        self.now = T0
        self.operation = Operation()
        self.active = False

    def frame(
        self,
        position: GatePosition,
        *,
        moving: bool = False,
        fast: bool = False,
        confirmed: GatePosition = GatePosition.UNKNOWN,
        current: bool = False,
        step: float = 1.0,
        confidence: float = 0.9,
    ) -> None:
        self.now += timedelta(seconds=step)
        self.journal.observe(
            Observation(
                position,
                confidence,
                is_moving=moving,
                frame_change=0.4 if moving else 0.01,
                timestamp=self.now,
                travel=0.5 if position is PARTIAL else None,
            ),
            confirmed=confirmed,
            confirmation_current=current,
            fast=fast,
            fast_hz=4.0,
            operation=self.operation,
            controller_active=self.active,
        )

    def settled(self, position: GatePosition, frames: int = 3) -> None:
        for _ in range(frames):
            self.frame(position, confirmed=position, current=True)

    def travel(self, start: GatePosition, end: GatePosition, seconds: int = 10) -> None:
        """Moving frames at 4 Hz, a still hold, then the slow rate again."""
        for _ in range(seconds * 4):
            self.frame(PARTIAL, moving=True, fast=True, confirmed=start, step=0.25)
        for _ in range(8):
            self.frame(end, fast=True, confirmed=start, step=0.25)
        self.frame(end, confirmed=start)


def journal(**kwargs: object) -> GateJournal:
    return GateJournal(
        slow_hz=1.0,
        travel_timeout_seconds=35.0,
        relay_script="script.main_gate_relay_pulse",
        **kwargs,
    )


def lines(caplog: pytest.LogCaptureFixture, level: int | None = None) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "gate" and (level is None or record.levelno == level)
    ]


def test_commanded_travel_is_attributed_and_logged_once(caplog) -> None:
    caplog.set_level(logging.INFO)
    feed = Feed(journal())
    feed.settled(CLOSED)
    feed.operation = Operation(
        target=GateTarget.OPEN,
        source="home_assistant",
        source_detail="MQTT cover",
        last_relay_pulse=feed.now,
    )
    feed.active = True
    feed.travel(CLOSED, OPEN)
    feed.settled(OPEN)

    log = lines(caplog)
    assert log[:2] == ["Camera online", log[1]]
    assert log[1].startswith("GATE CLOSED  first confirmed endpoint")
    start = next(line for line in log if line.startswith("MOTION START"))
    assert "1 -> 4 Hz" in start
    assert "OPEN command from Home Assistant/HomeKit (MQTT cover)" in start
    end = next(line for line in log if line.startswith("MOTION END"))
    assert "4 -> 1 Hz" in end
    assert "PARTIALLY_OPENx40" in end
    assert any(
        line.startswith("GATE OPEN  was CLOSED") and "OPEN command" in line for line in log
    )
    assert not lines(caplog, logging.WARNING)


def test_motion_without_a_command_warns_and_checks_the_relay_script(caplog) -> None:
    caplog.set_level(logging.INFO)
    probed: list[bool] = []

    async def probe() -> datetime | None:
        probed.append(True)
        return T0 - timedelta(hours=8)

    async def scenario() -> None:
        feed = Feed(journal(script_probe=probe))
        feed.settled(CLOSED)
        feed.travel(CLOSED, OPEN)
        feed.settled(OPEN)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(scenario())

    warnings = lines(caplog, logging.WARNING)
    assert warnings[0].startswith("MOTION START")
    assert "NOT this app (no relay pulse sent since startup)" in warnings[0]
    assert probed == [True]
    assert any("Home Assistant did not pulse the relay" in line for line in lines(caplog))
    assert any(
        line.startswith("GATE OPEN  was CLOSED") and "NOT this app" in line
        for line in lines(caplog)
    )


def test_relay_script_run_by_something_else_is_named() -> None:
    gate = journal()
    level, message = gate.describe_script_run(T0, T0 - timedelta(seconds=3), None)
    assert level == logging.WARNING
    assert "this app did not run it" in message
    # A run that matches this app's own pulse is not blamed on anything else.
    level, _ = gate.describe_script_run(T0, T0 - timedelta(seconds=3), T0 - timedelta(seconds=3))
    assert level == logging.INFO


def test_gate_stopped_part_way_is_reported_as_a_hang_and_cleared(caplog) -> None:
    caplog.set_level(logging.INFO)
    feed = Feed(journal())
    feed.settled(CLOSED)
    feed.travel(CLOSED, PARTIAL)
    for _ in range(12):
        feed.frame(PARTIAL, confirmed=CLOSED)

    hangs = [line for line in lines(caplog, logging.WARNING) if line.startswith("HANG")]
    assert len(hangs) == 1
    assert "PARTIALLY OPEN" in hangs[0]
    assert "travel 0.50" in hangs[0]

    feed.settled(CLOSED)
    assert any(line.startswith("Stall cleared: gate CLOSED") for line in lines(caplog))


def test_still_gate_with_wobbling_confidence_is_uncertain_not_hung(caplog) -> None:
    caplog.set_level(logging.INFO)
    feed = Feed(journal())
    feed.settled(CLOSED)
    for _ in range(12):
        feed.frame(CLOSED, confirmed=CLOSED, confidence=0.6)
    warnings = lines(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert warnings[0].startswith("UNCERTAIN")


def test_motion_that_leaves_the_gate_where_it_was_says_so(caplog) -> None:
    caplog.set_level(logging.INFO)
    feed = Feed(journal())
    feed.settled(CLOSED)
    feed.travel(CLOSED, CLOSED, seconds=2)
    feed.settled(CLOSED)
    assert any(line.startswith("GATE CLOSED  unchanged after motion") for line in lines(caplog))


def test_motion_longer_than_a_gate_travel_is_flagged_once(caplog) -> None:
    caplog.set_level(logging.INFO)
    feed = Feed(journal())
    feed.settled(CLOSED)
    feed.operation = Operation(target=GateTarget.OPEN, source="web_ui", last_relay_pulse=feed.now)
    feed.travel(CLOSED, OPEN, seconds=50)
    long = [line for line in lines(caplog) if line.startswith("Motion has continued")]
    assert len(long) == 1


def test_camera_outage_is_logged_once_with_its_duration(caplog) -> None:
    caplog.set_level(logging.INFO)
    gate = journal()
    feed = Feed(gate)
    feed.settled(CLOSED)
    for second in range(5):
        gate.camera_error(TimeoutError("timed out"), now=feed.now + timedelta(seconds=second))
    feed.now += timedelta(seconds=20)
    feed.settled(CLOSED, frames=1)
    log = lines(caplog)
    assert sum(line.startswith("Camera frame failed") for line in log) == 1
    assert any(line.startswith("Camera back after 21.0 s (5 failed frames)") for line in log)


def test_hourly_summary(caplog) -> None:
    caplog.set_level(logging.INFO)
    feed = Feed(journal(heartbeat_seconds=10.0))
    feed.settled(CLOSED, frames=12)
    summary = [line for line in lines(caplog) if line.startswith("Hourly summary")]
    assert len(summary) == 1
    assert "gate CLOSED" in summary[0]


def test_retained_mqtt_command_is_never_acted_on(caplog) -> None:
    caplog.set_level(logging.INFO)
    requested: list[object] = []
    mqtt = MqttCover(lambda: {})
    mqtt._loop = SimpleNamespace()  # Must not be used for a retained command.
    mqtt.controller = SimpleNamespace(request_state=lambda *a, **k: requested.append(a))
    message = SimpleNamespace(payload=b"OPEN", retain=True, topic="gate_vision/main_gate/set")
    mqtt._on_message(None, None, message)
    assert requested == []
    assert any("IGNORED retained MQTT command" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(4.25, "4.2 s"), (192, "3m12s"), (7500, "2h05m")],
)
def test_format_duration(seconds: float, text: str) -> None:
    assert format_duration(seconds) == text
