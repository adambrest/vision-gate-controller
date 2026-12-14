# Vision Gate Controller — Home Assistant Yellow

Vision Gate Controller is my personal Home Assistant app, tailored to my gate and camera on Home Assistant Yellow. GitHub supports updates, change tracking, and maintenance of my installation. It publishes `cover.main_gate` through MQTT Discovery. Camera vision supplies physical state; every command calls `script.main_gate_relay_pulse` through Home Assistant's internal Supervisor/Core proxy and verifies the requested endpoint.

## Runtime

- Stationary and idle: one camera snapshot per second.
- Detected movement: four snapshots per second, held for two seconds after the last movement frame.
- The Home Assistant Ingress control dashboard is always available.
- Frames are processed in memory and are never accumulated on disk.

Position and motion are independent. For example, the gate can be `PARTIALLY_OPEN` and `MOVING` simultaneously. No new command is sent while motion is detected (see Command verification).

## Ownership

Vision Gate Controller owns the physical gate state, vision classification,
controller state, and command verification. Home Assistant owns everything
about presentation: the dashboard icon, any icon templating or customisation,
and the HomeKit presentation. The app publishes no icon and contains no
icon-selection logic, so icons are changed entirely in Home Assistant.

## Home Assistant cover states

`cover.main_gate` publishes only valid Home Assistant Cover states:

| State | Meaning |
| --- | --- |
| `open` | Last completed endpoint confirmed by the camera is OPEN. |
| `closed` | Last completed endpoint confirmed by the camera is CLOSED. |
| `opening` | An OPEN command received through the Home Assistant cover is pulsing or waiting for the gate, or the camera sees the gate leave CLOSED. |
| `closing` | A CLOSE command received through the Home Assistant cover is pulsing or waiting for the gate, or the camera sees the gate leave OPEN. |
| `unknown` | No completed endpoint has been confirmed since startup. |
| `unavailable` | Home Assistant's own state when availability is withdrawn. |

`get_effective_cover_state()` in `app/cover_state.py` resolves the cover state.
A Home Assistant cover command reports `opening` or `closing` from the moment
its relay pulse is sent. A command that ends without a pulse (already at
target, camera state unknown, gate moving) never reports them, so the cover
does not flash `opening` -> `open`. HomeKit commands arrive through this same cover integration;
the MQTT command does not identify whether HomeKit or Home Assistant originated it.

Travel no cover command explains (a remote, the physical button, the web UI)
is reported from the camera by `ObservedTravel` in `app/cover_state.py`. It
starts on a moving frame that no longer reads as the last completed endpoint,
so a vehicle passing an open gate does not start it, and the direction is away
from that endpoint. The cover then shows `opening` or `closing` until rolling
camera confirmation establishes an endpoint. If the gate instead stands still
for 5 seconds without one, or motion lasts past the travel timeout, the cover
returns to its last completed endpoint. Home Assistant and HomeKit therefore
see two state changes for such a move: one when it starts and one when it ends.

The `obstructed` and `fault` flags are also published, combined, as the cover
attribute `obstruction-detected`. Home Assistant's HomeKit bridge copies that
attribute to the garage door's ObstructionDetected flag, so the Home app shows
an error on the gate with no further setup. HomeKit therefore sees `open`,
`closed`, `opening`, `closing` and an error. A partial reading raises the fault
only after it has held, still, for 10 seconds. A failed command's fault ends once
the camera has seen the gate settled at an endpoint after it, so later unsure
frames or movement in front of the camera do not bring it back. A press
refused because the gate was moving is not a fault. The log records each
change of the flag with its cause (`HomeKit error flag: ...`).

Custom states such as `partial`, `moving`, `fault`, `stopped`, or `error` are
never emitted. They exist internally and are exposed as attributes only:
`vision_state`, `confirmed_state`, `is_moving`, `controller_state`,
`controller_status`, `target_state`, `obstructed`, `fault`, `fault_reason`,
`last_result` and a few more (`ATTRIBUTE_KEYS` in `app/mqtt_cover.py`). Attributes are
published only when one of them changes; each publish is a Home Assistant
state change. Per-frame values such as confidence, scores and recent frames
stay on the web UI. A gate stopped mid-travel holds its last completed cover
state with
`vision_state: PARTIAL`, `fault: true`, and
`fault_reason: gate_stopped_mid_travel`.

## Obstruction

`obstructed` is `true` when the gate is open and something is in the
**obstruction zone**: the ground in front of the gate, the gateway and the
paving beyond it, cut at the sidewalk/road line (`obstruction_zone`, drawn in
pink on the web UI's camera frame). The camera decides where things are;
UniFi Protect's person, vehicle and animal sensors cover the whole picture
and cannot.

- Part of the zone unlike any learned empty picture of it, covering at least
  `obstruction_threshold` of the zone (default 0.02, about a person) for 3
  seconds: `obstruction_cause` is `zone`. Only frames that read the gate as
  OPEN are judged, so a gate stopped part-way is a fault, not an obstruction.
- While Protect detects a person, vehicle or animal, half that is enough and
  there is no wait: `obstruction_cause` is `person`, `vehicle` or `animal`.
  A Protect detection with nothing changed in the zone (someone on the road)
  does not count.

It returns to `false` once the zone has matched an empty picture for 3
seconds, and at once on any closed reading or any gate travel, whatever
closed the gate.
While it is `true`:

- a close command from Home Assistant, HomeKit or the web UI is refused with
  result `OBSTRUCTED` and no pulse is sent. Open commands are unaffected. The
  web UI's manual relay pulse is the override and still works;
- the Home app shows the gate with an obstruction error.

`corridor_clear_since` is the time the open gate's zone was last judged
clear and still, or `null` while it is obstructed, something moves in it, the
gate travels or is not open. It changes only on those events, so an automation
can wait for "clear for 5 minutes" without a per-second attribute.

### Overnight auto-close

At 00:00, 02:00 and 04:00, if the gate is open, this closes it once the
corridor has been clear and still for 5 minutes. A wait that has not finished
by 01:55 after its start gives up, so runs never overlap. Paste it into a new
automation in YAML mode:

```yaml
alias: Main gate - overnight auto-close
description: Close the open gate once its corridor has been clear for 5 minutes.
mode: single
triggers:
  - trigger: time
    at: ["00:00:00", "02:00:00", "04:00:00"]
conditions:
  - condition: state
    entity_id: cover.main_gate
    state: open
actions:
  # Re-checked when the cover changes and once a minute (it uses now()).
  - wait_template: >-
      {% set since = state_attr('cover.main_gate', 'corridor_clear_since') %}
      {{ not is_state('cover.main_gate', 'open')
         or (state_attr('cover.main_gate', 'obstructed') == false
             and since is not none
             and now() - as_datetime(since) >= timedelta(minutes=5)) }}
    timeout: "01:55:00"
    continue_on_timeout: false
  - condition: state
    entity_id: cover.main_gate
    state: open
  - action: cover.close_cover
    target:
      entity_id: cover.main_gate
```

The app still refuses the close if something enters the corridor in the
second between the check and the command.

### How the zone is judged

The zone is compared, in 8-pixel blocks at 640x360, with pictures of it
empty. A block differs when its edges or its brightness (after the
frame-wide brightness change is taken out) do not match; it must differ in
two of the last three frames, so leaves in the wind do not count. The
measure (`obstruction` on the web UI) is the largest connected patch of
differing blocks, as a share of the zone's 354 blocks. Each frame is lined
up with the picture first, so camera shake of a few pixels is ignored.

The empty pictures are learned from the live camera, while the gate is open
and still, the zone matches and Protect detects nothing: slowly, so evening
light is followed, and as a new picture every 30 minutes, so day, dusk, IR
and night each keep their own. When the whole picture changes at once (the
IR switching on) while the zone was clear, the new look is learned at once.
Up to 32 learned pictures are kept in `/data`, across restarts; changing
`obstruction_zone` discards them.

On the reference images, with simulated sensor noise:

| case | measure |
| --- | --- |
| Empty, noise, 15% brighter, 2 to 6 px shake | 0.000 |
| Person-sized box in the zone | 0.025 to 0.051 |
| Car-sized box in the zone | 0.18 to 0.20 |
| Car-sized box on the road outside the zone | 0.000 |
| Empty, but in light never learned (e.g. IR against day) | 0.69 to 0.89 |

The last row is the important limit: a look of the empty zone it has never
learned reads as obstructed. That fails safe (a close is refused and the
overnight close is skipped), but on first install nothing is learned yet. With
the gate open and the zone empty, press **Zone is empty: learn it** on the web
UI once, by day and once at night, and it learns from there. Not measured:
real people and cars on the live camera, rain, headlights. The gate's own
safety beam remains the protection against closing on something.

## Availability

Availability is tracked separately from gate position. The entity is available
while the app is running, Home Assistant communication works, and the camera is
usable for gate-state monitoring. A single failed camera frame never withdraws
it; the camera must stay offline for `camera_unavailable_after_seconds`
(default 15). A dependency that makes gate-state monitoring impossible, such as
a missing reference set, withdraws availability immediately. Availability
returns as soon as camera frames resume.

Home Assistant is pushed a fresh entity update whenever opening or closing
begins, from an integration command or as seen by the camera, OPEN or CLOSED is confirmed, an operation
fails or aborts, availability changes, or a diagnostic fault changes. No manual
refresh or unrelated polling delay is involved.

## Supported actions

`cover.main_gate` keeps device class `gate` and advertises OPEN and CLOSE only.
Set position, tilt, and stop are deliberately not advertised: the gate is a
toggle relay verified by camera, and travel cannot be halted on command.

## Stability

Rolling confirmation uses a lower bar to hold a confirmation than to earn one.
Three frames at 0.80 confidence acquire it; two frames at 0.70 keep it. With a
single threshold, a stationary gate whose confidence sits near the line flaps
between its position and `unknown`, which reads as the entity misbehaving.
Motion is the one exception and drops the confirmation immediately, since a
moving gate really is changing position.

A still gate read as almost at an endpoint also confirms it: almost open for 3
frames in a row confirms open, almost closed for 8 frames confirms closed. A
partial reading is "almost" an endpoint when it scores at least 0.88 against
the open references and 0.08 more than against closed, or 0.91 against closed
and 0.10 more than against open. Of the eleven labelled partial frames, the two
named mostly-closed read almost closed, two near-open frames read almost open,
and no mid-travel frame reads as either. Motion restarts the count. A gate left
a crack short of an endpoint can therefore be reported at it.

The cover retains the last completed endpoint while internal vision diagnostics
continue to report uncertain or partial observations. It starts as `unknown`.

## Working the gate by hand

The Ingress page carries a plain relay pulse that works regardless of gate
state. It is a bare toggle: it claims no target,
verifies no result, and is not treated as a fault. It still refuses to fire
while the gate is moving, and while another operation is running.

## Command verification

Each explicit request sends at most one relay pulse. The controller waits up to
`gate_travel_timeout_seconds` for the target, then ends verification without
sending another pulse. The target counts as reached once two consecutive still
frames read it at 0.70 confidence or more (the bar that holds a confirmation),
or once rolling confirmation acquires it. That success sets the cover's
endpoint straight away, so the cover does not wait for the stricter
three-frames-at-0.80 confirmation. A gate that stops mid-travel or remains at the wrong
endpoint is left alone. Camera observations never initiate gate commands; the
relay is only ever pulsed by an OPEN/CLOSE command or the manual pulse button.

A command is refused while the gate is moving, and for 3 seconds after any
pulse, before the camera can see it move: on a toggle relay another pulse stops
or reverses the gate. Otherwise it is accepted, including when the gate has
stalled part-way or its state is unknown; only a gate clearly at the target
already is left alone. Every press is judged on its own: repeated presses get
no special treatment. A press while a Home Assistant/HomeKit command waits on a
gate that has stopped short takes that command over and pulses again; the
earlier command ends as `SUPERSEDED`. Web UI commands neither take over nor are
taken over.

The default endpoint travel tolerance is 0.10 (previously 0.08). Existing options
using 0.08 migrate to 0.10; other custom values are preserved.

## Gate travel

Region similarity cannot separate a nearly-open gate from a fully open one.
Measured on this camera, a gate at 82% travel scored OPEN at 0.94 confidence,
and the gap between 90% and 100% travel was about 0.01 - far inside day/night
variation, so no threshold on that score can separate them.

`GateTravel` measures the gate leaf's leading edge column by column against the
reference set and reports travel from 0.0 (closed) to 1.0 (fully open).
References are compared individually and maximised over, never averaged: day,
IR and night frames of the same scene look nothing alike. The edge is the end
of the leaf's contiguous run, so a fence post or a parked vehicle further along
the region cannot pin it.

### The gate travel corridor

`GATE_POINTS` covers only the corridor the leaf sweeps between parked and
closed. It is derived from what changes between the closed and open references
in all three lighting conditions, so it excludes the road, the driveway beyond
the gate and the paving below. The previous polygon reached into the road,
where passing vehicles, a crane and moving shadows were measured as though they
were the gate.

### Measured accuracy

Against the labelled reference set, with the eleven partial frames held out of
calibration:

| | result |
| --- | --- |
| Endpoints, in-set | 6/6 exact (open 100%, closed 0%) |
| Endpoints, leave-one-out | 5/6 (open 3/3, closed 2/3) |
| Held-out partial frames detected | 4/11 |
| Held-out partial frames read as an endpoint (with the clearance check) | 1/11 |
| Endpoint frames misread as partial | 0 |

Travel alone reads a leaf stopped just short of open as fully open, because an
angled, nearly-folded leaf matches no closed reference. OPEN therefore also
requires the columns beside the parked leaf to match an open gate
(`open_clearance_minimum`, default 0.50). Held-out open frames score at least
0.64 there; the near-open partials that used to confirm OPEN score about 0.37.

Endpoints are reliable. **Partial position is not solved.** Four approaches
were measured and rejected:

| approach | result | why it fails |
| --- | --- | --- |
| Whole-region similarity | partial indistinguishable from open | encodes lighting, not gate position |
| Three-class nearest neighbour | 4/14 | nearest neighbour of a closed frame is a partial frame of the same lighting |
| Per-column slat texture | 3/14 | at night the far half of the gate is unlit and has no texture |
| Leading-edge template match | 4/17 | locks onto the fixed end post, present in every frame |

The per-column reference comparison in use is the best of them, and its limit
is structural: the leaf has periodic slats, so a translated gate never aligns
with a closed reference, and correlation collapses. Frames whose slats happen
to align score as closed; the rest do not.

Solving partial position properly needs either substantially more labelled data
with a learned model, or a limit switch on the gate motor. The camera is
reliable for the endpoints and for detecting motion, which is what the
controller depends on.

## Runtime cost

Camera frames are decoded at half size, which cuts a 1920x1080 frame from
6.2 MB to 1.6 MB and about 28% of the per-frame CPU. The gate polygon is scaled
from the frame dimensions, so decoding smaller changes no geometry. OpenCV is
capped at two threads because it otherwise starts one per core and thrashes on
frames this small.

## References

Every supported image file beneath `references/open` and `references/closed` is enumerated, logged by filename, transformed through the same pipeline, and used. There is no filename allowlist or maximum count. The classifier becomes operational when at least one valid OPEN and one valid CLOSED image exist.

The reference set contains OPEN and CLOSED frames from my camera in day, IR,
and night conditions. These frames are part of the app image and tie the
classifier to this particular gate and viewpoint.

## Entity transport

MQTT Discovery is used because an App cannot directly register a functional Home Assistant cover over the Core REST API. MQTT supplies a native commandable entity without a companion custom integration or a second control server. It requires the official Mosquitto Broker App and Home Assistant MQTT integration.

All MQTT traffic remains inside Home Assistant. Camera and relay access use `http://supervisor/core/api` with the injected `SUPERVISOR_TOKEN`; no HA URL or long-lived token is configured.

## Web control

The Ingress page is always on and deliberately minimal. It shows camera availability,
the latest camera frame, OPEN/CLOSE controls, and the richer internal states. It
distinguishes the formal Home Assistant cover state from the diagnostics beside
it, so `Home Assistant state: opening`, `Vision state: MOVING`, and
`Controller target: OPEN` are shown as separate rows. The controls call the same
GateController as `cover.main_gate`.

Camera sampling is fixed at 1 Hz while stationary and 4 Hz after movement is detected.
Old polling values retained in an existing App's `options.json` are ignored. The browser
checks the lightweight status endpoint at 4 Hz so it can display movement promptly.

See [Runtime behaviour](DOCS.md) for more detail on this installation.

Camera-detected manual travel updates the cover only after a completed OPEN or
CLOSED endpoint is confirmed. A stationary partial gate never triggers recovery.
