# Runtime behaviour

This app serves my own gate installation on Home Assistant Yellow. The source,
reference images, and automated image build are kept on GitHub to make personal
updates and maintenance easier.

## Home Assistant connection

The camera is `camera.garage_high_resolution_channel`, and
`script.main_gate_relay_pulse` produces the momentary relay pulse. Camera and
relay access use Home Assistant’s internal Supervisor/Core proxy. MQTT Discovery
provides `cover.main_gate` through the local broker and MQTT integration.

The cover supports open and close. It reports `open`, `closed`, `opening`,
`closing`, or `unknown`; Home Assistant shows `unavailable` when monitoring is
unavailable. Richer vision, controller, and fault information appears as
attributes. An obstructed corridor and the fault both appear in HomeKit as the
gate's obstruction (error) flag, through the `obstruction-detected` attribute.
A failed command's fault ends once the camera has seen the gate settled at an
endpoint, and a press refused because the gate was moving is not a fault.
Every change of the HomeKit error flag is logged with its cause. Home Assistant owns icons
and HomeKit presentation.

A still gate read as almost open for 3 frames is confirmed open; almost closed
for 8 frames, closed.

## Camera observations

Sampling runs at one frame per second while stationary and four while movement
is detected, with a two-second hold after movement. Frames are processed in
memory. Rolling confirmation reduces state changes caused by isolated uncertain
frames, while motion immediately clears the previous position confirmation.

The gate polygon describes the corridor swept by my gate leaf. OPEN and CLOSED
reference frames cover day, IR, and night conditions. Partial frames are held
out for evaluation and are never loaded as classifier references.

Travel is measured from 0.0 (closed) to 1.0 (open) and appears in diagnostics.
It does not reliably distinguish every partial position across lighting
conditions. The endpoint travel veto is disabled by default because held-out
reference testing still exposes errors. The offline classification tool
supports evaluation of these limitations against the production pipeline.

## Controls and diagnostics

The Ingress dashboard shows the live frame, gate polygon, rectified gate region,
classifier observations, references, controller state, attempts, and results.
The Home Assistant cover state appears separately from internal vision and
controller diagnostics. Dashboard open and close actions use the same controller
as the cover entity.

The manual relay control is a plain toggle with no target or result verification.
It works whatever the camera reports, but remains blocked while motion or
another operation is active.

## Command verification

Startup never pulses the relay. A restart discards any prior in-progress command
and re-establishes state from camera observations. Commands are refused while the
gate is moving and for 3 seconds after any pulse. A gate stalled part-way or in
an unknown state accepts commands; a gate already clearly at the target is
left alone.

Each explicit operation sends at most one pulse and verifies the result until
its travel timeout. Each press is judged on its own. A press while the gate
moves is refused; a press on a command whose gate has stopped short takes it
over and pulses again. No retry or camera-triggered recovery is performed, including
when the gate stays partially open or at the wrong endpoint.

A command the camera contradicts is dropped after 5 seconds without another
pulse: the gate standing still at the other endpoint ends it as
`OTHER_ENDPOINT` and the cover reports the endpoint the camera shows; the gate
stopped part way ends it as `STOPPED_PART_WAY` and the cover returns to its
last completed endpoint. A press from a part-way gate can run either way, so
the cover ends on whichever endpoint the camera then sees.

Travel started by a remote, the physical button or the web UI is reported from
the camera: the cover shows opening or closing once the gate is seen leaving
its last completed endpoint, then the endpoint it is confirmed at. The
direction is assumed to be away from that endpoint. If the gate stands still
for 5 seconds without reaching a confirmed endpoint, the cover returns to its
last completed one. HomeKit and Home Assistant commands share the MQTT cover
path and cannot be distinguished by this app.
The default endpoint travel tolerance is 0.10.

The `obstructed` attribute is `true` when the gate is open and something is
in the obstruction zone (`obstruction_zone`, 1280x720 points: the ground in
front of the gate up to the sidewalk/road line, pink on the web UI frame). The
zone is compared with learned pictures of it empty; a patch covering
`obstruction_threshold` of it (default 0.02) for 3 seconds sets it, or half
that at once while UniFi Protect detects a person, vehicle or animal.
`obstruction_cause` says which: `zone`, `person`, `vehicle` or `animal`.
Protect's sensors cover the whole camera, so a detection with no change in
the zone does not count. Any closed reading or gate travel clears it at once.
While it is `true`, close commands are refused as `OBSTRUCTED` with no pulse;
open commands and the manual relay pulse still work. `corridor_clear_since`
gives the time the open zone was last judged clear and still, for automations
that close the gate unattended (see the README). A look of the empty zone not
yet learned reads as obstructed: after installing, with the gate open and the
zone empty, press **Zone is empty: learn it** on the web UI, by day and at
night. `obstruction_threshold` 0 disables the check.

The web UI shows the camera's three UniFi Protect detections: person,
vehicle and pet. For each: detected now or clear, when it was last detected
and for how long, a snapshot from Protect's recording one second after it
began, and a clip of the whole detection (2 seconds either side, at most 5
minutes) that plays as a timelapse of about 20 seconds when longer. The
sensors are found on the camera's device by their `_person_detected`,
`_vehicle_detected` and `_animal_detected` endings; `person_entity`,
`vehicle_entity` and `animal_entity` override them. Snapshots and clips come
through UniFi Protect's Home Assistant integration, so they need Protect to
have recorded that moment, and an integration set up with a Protect user
login (an API-key-only setup serves no event media). Only detections that
begin while the gate is open are shown: someone walking past the closed gate
is not recorded.

Home Assistant's Protect sensors say only that the camera detects something,
not where, so they help the obstruction zone but do not replace it.

A single failed camera frame does not withdraw availability. The default camera
offline threshold is fifteen seconds; missing references prevent monitoring
immediately. Camera vision is not an obstruction sensor, and the gate’s physical
safety systems remain authoritative.

## Reading the log

The app log is a journal of the gate, one line per event, in local time.
Every gate movement appears as a `MOTION START` / `MOTION END` pair, which is
also where the camera switches between 1 Hz and 4 Hz. `MOTION START` names the
cause. If this app did not pulse the relay, the line is a warning reading
`NOT this app`, followed by a line saying whether Home Assistant ran
`script.main_gate_relay_pulse` just before the motion. If it did, the Home
Assistant Logbook entry at that time names what ran it. If it did not, the gate
was moved outside Home Assistant: a remote, keypad, button, or the gate
controller itself.

| Line | Meaning |
| --- | --- |
| `GATE OPEN  was CLOSED \| cause: ...` | A new endpoint was confirmed, with the motion that caused it |
| `GATE CLOSED  unchanged after motion` | Something moved in view but the gate stayed put |
| `HANG  gate stopped PARTIALLY OPEN` | The gate has been still for 10 s part way through travel |
| `UNCERTAIN` | The gate is still, but no endpoint has been confirmed for 10 s |
| `COMMAND` / `RESULT` / `REFUSED` | Commands from Home Assistant/HomeKit or the web UI, and how they ended |
| `HA cover state: closed -> opening` | What Home Assistant and HomeKit were told |
| `IGNORED retained MQTT command` | A stale retained command on the broker. Clear it as the line shows |
| `Hourly summary` | Proof the app was running, with frame and motion counts |
