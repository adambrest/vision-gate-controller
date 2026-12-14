"""The single source of truth for what Home Assistant is told about the gate.

Gate Vision owns physical state, vision classification, controller state, and
command verification. Presentation - dashboard icons, icon templates, HomeKit -
belongs to Home Assistant, so nothing here decides how the entity looks.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app.models import (
    CoverState,
    GatePosition,
    GateTarget,
    Observation,
    OperationResult,
    VisionState,
)


FAULT_REASONS: dict[OperationResult, str] = {
    OperationResult.RELAY_FAILED: "relay_command_failed",
    OperationResult.FAILED_AFTER_3_ATTEMPTS: "target_not_reached_after_three_attempts",
    OperationResult.ABORTED_UNCERTAIN: "camera_evidence_uncertain",
    OperationResult.STATE_UNKNOWN: "gate_state_unknown_when_commanded",
    OperationResult.OTHER_ENDPOINT: "gate_at_other_endpoint_after_command",
    OperationResult.STOPPED_PART_WAY: "gate_stopped_mid_travel",
}
# A manual pulse is a deliberate override, not a fault.
NON_FAULT_RESULTS = {
    OperationResult.MANUAL_PULSE_SENT,
    OperationResult.ALREADY_AT_TARGET,
    OperationResult.SUPERSEDED,
    # A press refused because the gate was moving says nothing is wrong with it.
    OperationResult.GATE_MOVING,
    # A refused close is reported through `obstructed`, not as a fault.
    OperationResult.OBSTRUCTED,
}


def get_effective_cover_state(
    *,
    active_target: GateTarget | None,
    confirmed: GatePosition,
    confirmation_current: bool,
    last_endpoint: GatePosition = GatePosition.UNKNOWN,
    is_moving: bool = False,
    observed_target: GateTarget | None = None,
) -> CoverState:
    """A command or camera-seen travel reports motion; otherwise hold an endpoint.

    `active_target` is a Home Assistant cover command whose pulse is going out.
    `observed_target` is travel the camera saw without one (`ObservedTravel`).
    """
    if active_target is GateTarget.OPEN:
        return CoverState.OPENING
    if active_target is GateTarget.CLOSED:
        return CoverState.CLOSING
    if observed_target is GateTarget.OPEN:
        return CoverState.OPENING
    if observed_target is GateTarget.CLOSED:
        return CoverState.CLOSING
    if confirmation_current and not is_moving:
        if confirmed is GatePosition.OPEN:
            return CoverState.OPEN
        if confirmed is GatePosition.CLOSED:
            return CoverState.CLOSED
    if last_endpoint is GatePosition.OPEN:
        return CoverState.OPEN
    if last_endpoint is GatePosition.CLOSED:
        return CoverState.CLOSED
    return CoverState.UNKNOWN


@dataclass(slots=True)
class ObservedTravel:
    """Gate travel the camera sees that no Home Assistant command explains.

    A remote, the physical button or the web UI moves the gate without the
    cover being asked. Home Assistant and HomeKit are then told `opening` or
    `closing` when the gate leaves its endpoint, and the endpoint when it
    arrives, so a move is two state changes and not one at the very end.

    Travel starts after `start_frames` moving frames in a row that no longer
    read as the last completed endpoint, so a vehicle passing an open gate
    does not start it and one odd frame cannot. The direction is away from
    that endpoint; a toggle relay gives no other clue. Travel ends at once
    when the other endpoint is confirmed. Back at the endpoint it started
    from, it ends only once the gate has held there for `return_seconds`: a
    gate just starting to move still reads as that endpoint for a frame or
    two, which must not flip the cover back and forth. It also ends when the
    gate has stood still for `settle_seconds` without an endpoint (the cover
    then falls back to its last completed endpoint), or after
    `timeout_seconds`.
    """

    settle_seconds: float = 5.0
    timeout_seconds: float = 35.0
    start_frames: int = 2
    return_seconds: float = 2.0
    target: GateTarget | None = None
    _started_at: datetime | None = None
    _still_since: datetime | None = None
    _qualifying: int = 0
    _back_since: datetime | None = None
    # Motion outlasted the timeout. Nothing restarts until the scene is still.
    _expired: bool = False

    def update(
        self,
        observation: Observation,
        *,
        last_endpoint: GatePosition,
        at_endpoint: bool,
    ) -> GateTarget | None:
        now = observation.timestamp
        if not observation.is_moving:
            self._expired = False
        if at_endpoint:
            started_from = (
                None
                if self.target is None
                else GatePosition.CLOSED if self.target is GateTarget.OPEN else GatePosition.OPEN
            )
            if started_from is None or last_endpoint is not started_from:
                # Arrived at the other end, or no travel to end.
                self.reset()
                return None
            if self._back_since is None:
                self._back_since = now
            if (now - self._back_since).total_seconds() >= self.return_seconds:
                self.reset()
                return None
            return self.target
        self._back_since = None
        if self.target is None:
            qualifies = (
                observation.is_moving
                and not self._expired
                and last_endpoint in (GatePosition.OPEN, GatePosition.CLOSED)
                and observation.position is not last_endpoint
            )
            self._qualifying = self._qualifying + 1 if qualifies else 0
            if self._qualifying >= self.start_frames:
                self.target = (
                    GateTarget.OPEN if last_endpoint is GatePosition.CLOSED else GateTarget.CLOSED
                )
                self._started_at = now
                self._still_since = None
                self._qualifying = 0
            return self.target
        assert self._started_at is not None
        if (now - self._started_at).total_seconds() >= self.timeout_seconds:
            self.reset()
            self._expired = observation.is_moving
            return None
        if observation.is_moving:
            self._still_since = None
        elif self._still_since is None:
            self._still_since = now
        elif (now - self._still_since).total_seconds() >= self.settle_seconds:
            self.reset()
        return self.target

    def reset(self) -> None:
        self.target = None
        self._started_at = None
        self._still_since = None
        self._qualifying = 0
        self._back_since = None


@dataclass(slots=True)
class Obstruction:
    """Whether something is in the obstruction zone in front of the open gate.

    `share` is the zone's largest patch that matches none of its learned
    empty pictures (`app.zone`), as a share of the zone; None while there is
    nothing to compare with. It is the only source of where something is:
    UniFi Protect's detections cover the whole camera, so they cannot say.

    - `share` at least `threshold` for `settle_seconds`: obstructed ("zone").
      It clears the same way, so one odd frame changes nothing. Judged only
      on frames where the camera reads the gate itself as OPEN (`judge`):
      the leaf of a gate stopped part-way stands in the zone, and that is a
      fault, not an obstruction. Other frames hold the value.
    - while Protect detects a person, vehicle or animal (`protect`), half of
      `threshold` is enough and there is no settle time: Protect confirms
      there is an object, the zone says it is in front of the gate.

    It is never true unless the gate is open. `cover_open` false (any closed
    reading, or no open endpoint) or travel clears it at once, whatever
    closed the gate. With no `share` the value is held. A `threshold` of 0
    disables the check. `cause` names what set it: Protect's kinds, or "zone".

    While true, the controller refuses close commands, and Home Assistant's
    HomeKit bridge shows the gate with an obstruction error.
    """

    threshold: float = 0.02
    settle_seconds: float = 3.0
    obstructed: bool = False
    # When the open, still zone was last judged clear; None while it is
    # obstructed, travelling, not open or unjudged. Changes only on those
    # events, so an automation can wait for "clear for 5 minutes" without a
    # per-second attribute.
    clear_since: datetime | None = None
    cause: str | None = None
    _differs_since: datetime | None = None

    def update(
        self,
        observation: Observation,
        *,
        cover_open: bool,
        travelling: bool,
        share: float | None,
        protect: tuple[str, ...] = (),
        judge: bool = True,
    ) -> bool:
        if self.threshold <= 0.0 or not cover_open or travelling:
            self.obstructed = False
            self.cause = None
            self.clear_since = None
            self._differs_since = None
            return self.obstructed
        if share is None:
            self.clear_since = None
            self._differs_since = None
            return self.obstructed
        if protect and share >= self.threshold / 2:
            self.obstructed = True
            self.cause = ", ".join(protect)
            self.clear_since = None
            self._differs_since = None
            return self.obstructed
        if not judge:
            self.clear_since = None
            self._differs_since = None
            return self.obstructed
        if (share >= self.threshold) is self.obstructed:
            self._differs_since = None
        elif self._differs_since is None:
            self._differs_since = observation.timestamp
        elif (observation.timestamp - self._differs_since).total_seconds() >= self.settle_seconds:
            self.obstructed = not self.obstructed
            self.cause = "zone" if self.obstructed else None
            self._differs_since = None
        if self.obstructed or observation.is_moving or share >= self.threshold / 2:
            # Motion, or something in the zone not yet settled, is activity
            # even when nothing stops there.
            self.clear_since = None
        elif self.clear_since is None:
            self.clear_since = observation.timestamp
        return self.obstructed


def get_vision_state(
    *,
    latest: Observation,
    confirmed: GatePosition,
    confirmation_current: bool,
) -> VisionState:
    """Richer internal classification for diagnostics and the debug page."""
    if latest.is_moving:
        return VisionState.MOVING
    if confirmation_current:
        if confirmed is GatePosition.OPEN:
            return VisionState.OPEN
        if confirmed is GatePosition.CLOSED:
            return VisionState.CLOSED
    if latest.position is GatePosition.PARTIALLY_OPEN:
        return VisionState.PARTIAL
    return VisionState.UNKNOWN


def get_fault(
    *,
    available: bool,
    availability_reason: str | None,
    controller_active: bool,
    vision_state: VisionState,
    last_result: OperationResult | None,
    partial_settled: bool = True,
) -> str | None:
    """Diagnostic fault reason, or None. Never a Home Assistant cover state.

    The fault also drives the HomeKit error, so a passing partial frame must
    not raise it: `partial_settled` says the partial reading has held, still.
    """
    if not available:
        return availability_reason or "unavailable"
    if controller_active:
        return None
    if vision_state is VisionState.PARTIAL and partial_settled:
        return "gate_stopped_mid_travel"
    if vision_state in (VisionState.OPEN, VisionState.CLOSED):
        # The gate reached a confident endpoint, so an older failure is spent.
        return None
    if last_result is None or last_result in NON_FAULT_RESULTS:
        return None
    return FAULT_REASONS.get(last_result)


@dataclass(slots=True)
class Availability:
    """Availability of `cover.main_gate`, tracked apart from gate position.

    A single dropped camera frame must not withdraw the entity, so camera
    failure has to persist for `grace_seconds` before availability is lost.
    A dependency that stops gate-state monitoring outright withdraws it at once.
    """

    grace_seconds: float
    clock: Callable[[], float] = time.monotonic
    available: bool = True
    reason: str | None = None
    _failing_since: float | None = None

    def update(self, *, camera_online: bool, monitoring_ready: bool) -> bool:
        if not monitoring_ready:
            self._failing_since = None
            return self._set(False, "gate_state_monitoring_unavailable")
        if camera_online:
            self._failing_since = None
            return self._set(True, None)
        now = self.clock()
        if self._failing_since is None:
            self._failing_since = now
        if now - self._failing_since >= self.grace_seconds:
            return self._set(False, "camera_offline")
        return self.available

    def _set(self, available: bool, reason: str | None) -> bool:
        self.available = available
        self.reason = reason
        return available
