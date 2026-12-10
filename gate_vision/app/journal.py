"""The gate journal: a readable account of what the gate did and why.

Every line answers one of a few questions someone reading the log at breakfast
actually has: did the gate move, who or what moved it, where did it end up,
did it get stuck, and was the app watching the whole time. Per-frame detail
stays out of the log; it is summarised once per motion episode instead.

A motion episode is the span the camera runs at the fast frame rate, from the
first moving frame until the moving-poll hold expires. Using the frame-rate
window rather than raw per-frame motion keeps one gate travel as one episode
even when individual frames flicker between moving and still.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.models import GatePosition, Observation, Operation, OperationResult


LOGGER = logging.getLogger("gate")

ENDPOINTS = (GatePosition.OPEN, GatePosition.CLOSED)
SOURCE_LABELS = {
    "home_assistant": "Home Assistant/HomeKit",
    "web_ui": "web UI",
}
# Outcomes that mean the gate did not do what was asked.
PROBLEM_RESULTS = {
    OperationResult.RELAY_FAILED,
    OperationResult.ABORTED_UNCERTAIN,
    OperationResult.GATE_MOVING,
    OperationResult.STATE_UNKNOWN,
    OperationResult.FAILED_AFTER_3_ATTEMPTS,
    OperationResult.OTHER_ENDPOINT,
    OperationResult.STOPPED_PART_WAY,
    OperationResult.OBSTRUCTED,
}

ScriptProbe = Callable[[], Awaitable[datetime | None]]


def describe_source(source: str | None, detail: str | None = None) -> str:
    label = SOURCE_LABELS.get(source or "", source or "unknown source")
    return f"{label} ({detail})" if detail else label


def format_duration(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, secs = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def local_time(moment: datetime) -> str:
    return moment.astimezone().strftime("%H:%M:%S")


def describe_reading(observation: Observation) -> str:
    """One compact phrase for what the camera currently sees."""
    parts = [f"{observation.position.value} {observation.confidence * 100:.0f}%"]
    if observation.travel is not None:
        parts.append(f"travel {observation.travel:.2f}")
    return ", ".join(parts)


@dataclass(slots=True)
class MotionEpisode:
    started_at: datetime
    from_endpoint: GatePosition
    from_reading: str
    cause: str
    attributed: bool
    frames: int = 0
    moving_frames: int = 0
    peak_change: float = 0.0
    long_warned: bool = False
    # Run-length encoded camera readings across the episode.
    path: list[list[Any]] = field(default_factory=list)

    def add(self, observation: Observation) -> None:
        self.frames += 1
        self.moving_frames += observation.is_moving
        self.peak_change = max(self.peak_change, observation.frame_change)
        if self.path and self.path[-1][0] is observation.position:
            self.path[-1][1] += 1
        else:
            self.path.append([observation.position, 1])

    def describe_path(self, limit: int = 8) -> str:
        steps = [f"{position.value}x{count}" for position, count in self.path]
        if len(steps) > limit:
            steps = steps[: limit // 2] + ["..."] + steps[-limit // 2 :]
        return " > ".join(steps)


class GateJournal:
    def __init__(
        self,
        *,
        slow_hz: float,
        travel_timeout_seconds: float,
        stall_alert_seconds: float = 10.0,
        heartbeat_seconds: float = 3600.0,
        relay_script: str = "",
        script_probe: ScriptProbe | None = None,
    ) -> None:
        self.slow_hz = slow_hz
        self.travel_timeout_seconds = travel_timeout_seconds
        self.stall_alert_seconds = stall_alert_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.relay_script = relay_script
        self.script_probe = script_probe

        self.episode: MotionEpisode | None = None
        self._fast = False
        self._endpoint = GatePosition.UNKNOWN
        self._last_cause = "no motion seen since startup"
        # Endpoint the last finished motion episode started from, until the
        # gate confirms where it ended up.
        self._settle_from: GatePosition | None = None
        self._unsettled_since: datetime | None = None
        self._unsettled_frames = 0
        self._unsettled_partial_frames = 0
        self._stall_logged: str | None = None

        self._camera_online: bool | None = None
        self._camera_offline_since: datetime | None = None
        self._camera_failed_frames = 0

        self._period_started: datetime | None = None
        self._period_frames = 0
        self._period_camera_errors = 0
        self._period_episodes = 0
        self._period_unattributed = 0
        self._probe_tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ camera

    def camera_error(self, error: BaseException, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        self._camera_failed_frames += 1
        self._period_camera_errors += 1
        if self._camera_online is not False:
            LOGGER.warning("Camera frame failed: %s: %s", type(error).__name__, error)
            self._camera_offline_since = now
        self._camera_online = False
        self._heartbeat(now)

    def _camera_ok(self, now: datetime) -> None:
        if self._camera_online is None:
            LOGGER.info("Camera online")
        elif self._camera_online is False and self._camera_offline_since is not None:
            LOGGER.info(
                "Camera back after %s (%d failed frame%s)",
                format_duration((now - self._camera_offline_since).total_seconds()),
                self._camera_failed_frames,
                "" if self._camera_failed_frames == 1 else "s",
            )
        self._camera_online = True
        self._camera_offline_since = None
        self._camera_failed_frames = 0

    # ------------------------------------------------------------------- frames

    def observe(
        self,
        observation: Observation,
        *,
        confirmed: GatePosition,
        confirmation_current: bool,
        fast: bool,
        fast_hz: float,
        operation: Operation,
        controller_active: bool,
    ) -> None:
        now = observation.timestamp
        self._camera_ok(now)
        self._period_frames += 1

        if fast and not self._fast:
            self._start_episode(observation, fast_hz, operation, controller_active)
        if self.episode is not None:
            self.episode.add(observation)
            self._warn_long_motion(observation)
        if not fast and self._fast:
            self._end_episode(observation, fast_hz)
        self._fast = fast

        self._track_endpoint(observation, confirmed, confirmation_current)
        self._track_stall(observation, confirmation_current, fast)
        self._heartbeat(now)

    def _start_episode(
        self,
        observation: Observation,
        fast_hz: float,
        operation: Operation,
        controller_active: bool,
    ) -> None:
        now = observation.timestamp
        cause, attributed = self._attribute(now, operation, controller_active)
        stalled = self._stall_note(now)
        self.episode = MotionEpisode(
            started_at=now,
            from_endpoint=self._endpoint,
            from_reading=describe_reading(observation),
            cause=cause,
            attributed=attributed,
        )
        self._period_episodes += 1
        level = logging.INFO if attributed else logging.WARNING
        LOGGER.log(
            level,
            "MOTION START  frame rate %.0f -> %.0f Hz | last endpoint %s | camera %s, "
            "change %.2f | cause: %s%s",
            self.slow_hz,
            fast_hz,
            self._endpoint.value,
            describe_reading(observation),
            observation.frame_change,
            cause,
            stalled,
        )
        if not attributed:
            self._period_unattributed += 1
            self._probe_script(now, operation.last_relay_pulse)

    def _end_episode(self, observation: Observation, fast_hz: float) -> None:
        episode = self.episode
        self.episode = None
        if episode is None:
            return
        now = observation.timestamp
        self._last_cause = episode.cause
        LOGGER.info(
            "MOTION END    frame rate %.0f -> %.0f Hz | lasted %s, %d frames (%d moving), "
            "peak change %.2f | from %s to %s | path %s",
            fast_hz,
            self.slow_hz,
            format_duration((now - episode.started_at).total_seconds()),
            episode.frames,
            episode.moving_frames,
            episode.peak_change,
            episode.from_reading,
            describe_reading(observation),
            episode.describe_path(),
        )
        # Settling is judged from here: the gate has stopped, so it should
        # confirm an endpoint within a few frames or it is stuck.
        self._reset_unsettled(now)
        self._settle_from = episode.from_endpoint

    def _warn_long_motion(self, observation: Observation) -> None:
        episode = self.episode
        if episode is None or episode.long_warned:
            return
        elapsed = (observation.timestamp - episode.started_at).total_seconds()
        if elapsed < self.travel_timeout_seconds:
            return
        episode.long_warned = True
        LOGGER.warning(
            "Motion has continued for %s, longer than a full gate travel. Camera %s, "
            "change %.2f. Something other than the gate may be moving in view "
            "(vehicle, person, rain, insects on the lens, lights switching).",
            format_duration(elapsed),
            describe_reading(observation),
            observation.frame_change,
        )

    def _attribute(
        self,
        now: datetime,
        operation: Operation,
        controller_active: bool,
    ) -> tuple[str, bool]:
        pulse = operation.last_relay_pulse
        source = describe_source(operation.source, operation.source_detail)
        if pulse is not None:
            age = (now - pulse).total_seconds()
            if -1.0 <= age <= self.travel_timeout_seconds:
                what = (
                    f"{operation.target.value} command"
                    if operation.target is not None
                    else "manual relay pulse"
                )
                return f"{what} from {source}, relay pulsed {age:.1f} s earlier", True
        if controller_active:
            return (
                f"NOT this app: gate moved before the pending {source} command "
                "sent its pulse",
                False,
            )
        if pulse is None:
            note = "no relay pulse sent since startup"
        else:
            note = f"last relay pulse {local_time(pulse)}, {format_duration((now - pulse).total_seconds())} ago"
        return f"NOT this app ({note})", False

    # -------------------------------------------------------------- endpoints

    def _track_endpoint(
        self,
        observation: Observation,
        confirmed: GatePosition,
        confirmation_current: bool,
    ) -> None:
        if not confirmation_current or confirmed not in ENDPOINTS:
            return
        if confirmed is not self._endpoint:
            if self._endpoint is GatePosition.UNKNOWN:
                LOGGER.info(
                    "GATE %s  first confirmed endpoint since startup (camera %s)",
                    confirmed.value,
                    describe_reading(observation),
                )
            else:
                cause = self.episode.cause if self.episode is not None else self._last_cause
                LOGGER.info(
                    "GATE %s  was %s | cause: %s", confirmed.value, self._endpoint.value, cause
                )
            self._endpoint = confirmed
        elif self._settle_from is confirmed and self.episode is None:
            LOGGER.info(
                "GATE %s  unchanged after motion, so probably not the gate moving "
                "(vehicle, person, lights) | cause: %s",
                confirmed.value,
                self._last_cause,
            )
        if self.episode is None:
            self._settle_from = None

    # ----------------------------------------------------------------- stalls

    def _reset_unsettled(self, now: datetime | None) -> None:
        self._unsettled_since = now
        self._unsettled_frames = 0
        self._unsettled_partial_frames = 0

    def _track_stall(
        self,
        observation: Observation,
        confirmation_current: bool,
        fast: bool,
    ) -> None:
        now = observation.timestamp
        if fast:
            self._reset_unsettled(None)
            return
        if confirmation_current:
            if self._stall_logged is not None and self._unsettled_since is not None:
                LOGGER.info(
                    "Stall cleared: gate %s after %s",
                    self._endpoint.value,
                    format_duration((now - self._unsettled_since).total_seconds()),
                )
            self._stall_logged = None
            self._reset_unsettled(None)
            return
        if self._unsettled_since is None:
            self._unsettled_since = now
        self._unsettled_frames += 1
        self._unsettled_partial_frames += observation.position is GatePosition.PARTIALLY_OPEN
        elapsed = (now - self._unsettled_since).total_seconds()
        if self._stall_logged is not None or elapsed < self.stall_alert_seconds:
            return
        if self._unsettled_partial_frames * 2 >= self._unsettled_frames:
            self._stall_logged = "partial"
            LOGGER.warning(
                "HANG  gate stopped PARTIALLY OPEN: no endpoint confirmed for %s while "
                "still | camera %s | last endpoint %s | last motion cause: %s",
                format_duration(elapsed),
                describe_reading(observation),
                self._endpoint.value,
                self._last_cause,
            )
        else:
            self._stall_logged = "uncertain"
            LOGGER.warning(
                "UNCERTAIN  gate is still but no endpoint confirmed for %s | camera %s | "
                "last endpoint %s",
                format_duration(elapsed),
                describe_reading(observation),
                self._endpoint.value,
            )

    def _stall_note(self, now: datetime) -> str:
        if self._stall_logged is None or self._unsettled_since is None:
            return ""
        return (
            f" | was stalled {self._stall_logged} for "
            f"{format_duration((now - self._unsettled_since).total_seconds())}"
        )

    # ------------------------------------------------------------ script probe

    def _probe_script(self, motion_at: datetime, own_pulse: datetime | None) -> None:
        if self.script_probe is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._run_probe(motion_at, own_pulse))
        self._probe_tasks.add(task)
        task.add_done_callback(self._probe_tasks.discard)

    async def _run_probe(self, motion_at: datetime, own_pulse: datetime | None) -> None:
        assert self.script_probe is not None
        try:
            last_run = await self.script_probe()
        except Exception as exc:  # The probe is a diagnostic; never let it hurt.
            LOGGER.info("Could not check %s in Home Assistant: %s", self.relay_script, exc)
            return
        LOGGER.log(*self.describe_script_run(motion_at, last_run, own_pulse))

    def describe_script_run(
        self,
        motion_at: datetime,
        last_run: datetime | None,
        own_pulse: datetime | None,
    ) -> tuple[int, str]:
        script = self.relay_script or "the relay script"
        outside = (
            "Home Assistant did not pulse the relay through it, so the gate was moved by "
            "something outside this app's script: a remote, keypad or push button, another "
            "entity wired to the same relay, or the gate controller itself (auto-close timer, "
            "loop detector, power glitch)."
        )
        if last_run is None:
            return logging.INFO, f"{script} has no recorded run. {outside}"
        before = (motion_at - last_run).total_seconds()
        ours = own_pulse is not None and abs((last_run - own_pulse).total_seconds()) <= 3.0
        if -2.0 <= before <= 90.0 and not ours:
            return logging.WARNING, (
                f"{script} ran at {local_time(last_run)}, {before:.0f} s before the motion, "
                "and this app did not run it. Something in Home Assistant triggered the relay: "
                "an automation, a scene, the script exposed to HomeKit as a switch, or a "
                "dashboard button. The Home Assistant Logbook entry for that time names it."
            )
        return logging.INFO, (
            f"{script} last ran at {last_run.astimezone():%Y-%m-%d %H:%M:%S}, "
            f"{format_duration(before)} before the motion. {outside}"
        )

    # -------------------------------------------------------------- heartbeat

    def _heartbeat(self, now: datetime) -> None:
        if self._period_started is None:
            self._period_started = now
            return
        elapsed = (now - self._period_started).total_seconds()
        if elapsed < self.heartbeat_seconds:
            return
        LOGGER.info(
            "Hourly summary: gate %s, %d frames (%.2f Hz), %d camera error%s, "
            "%d motion episode%s (%d not from this app)",
            self._endpoint.value,
            self._period_frames,
            self._period_frames / elapsed if elapsed > 0 else 0.0,
            self._period_camera_errors,
            "" if self._period_camera_errors == 1 else "s",
            self._period_episodes,
            "" if self._period_episodes == 1 else "s",
            self._period_unattributed,
        )
        self._period_started = now
        self._period_frames = 0
        self._period_camera_errors = 0
        self._period_episodes = 0
        self._period_unattributed = 0

