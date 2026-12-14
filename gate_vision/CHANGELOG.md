# Changelog

## 1.2.22

- Obstruction is now judged in an obstruction zone: the ground in front of
  the gate, the gateway and the paving beyond, cut at the sidewalk/road line
  (`obstruction_zone`, pink on the web UI frame). It is compared with
  pictures of it empty, learned from the live camera while the gate is open
  and quiet, kept in `/data` across restarts. Noise, brightness changes and
  camera shake are ignored; the IR switching on is learned as a new look.
- UniFi Protect detections no longer set `obstructed` on their own: Home
  Assistant's sensors cover the whole picture, so a person on the road
  obstructed the gate in 1.2.20. They now count only with change in the zone,
  where they lower the bar and skip the 3-second wait.
- `obstruction_threshold` is now the share of the zone (default 0.02); the
  old default 0.20 is moved to 0.02. `obstruction_cause` `corridor` is now
  `zone`.
- Web UI: **Zone is empty: learn it**. A look of the empty zone never learned
  reads as obstructed, so after updating, press it once with the gate open
  and the zone empty, by day and at night.

## 1.2.21

- The UniFi Protect cards record only detections that begin while the gate
  is open; ones from a closed gate (people or cars passing outside) are left
  out, from live polling and from Home Assistant history at startup.
  A detection that began while closed and is still on when the gate opens
  still marks the gate obstructed.

## 1.2.20

- UniFi Protect's person, vehicle and animal detections now feed
  `obstructed`. Protect makes them only inside the camera's Detection Zone,
  drawn over the gate, so while one is on and the gate is open, `obstructed`
  is true at once: close commands are refused and HomeKit shows the
  obstruction error. The corridor comparison still catches what Protect does
  not classify, after 3 seconds. After a detection ends, `obstructed` clears
  once the corridor has looked clear for 3 seconds.
- New attribute `obstruction_cause`: `person`, `vehicle`, `animal`,
  `corridor` or null. The web UI and the `HomeKit error flag` log line show it.

## 1.2.19

- Cover no longer flips closing → open → closing when the gate starts to
  move. Travel used to start on one moving frame and end on the next frame
  that still read as the endpoint it left, which happens for a frame or two
  as the gate starts. Travel now starts after two moving frames in a row,
  ends at once at the other endpoint, and ends back at the starting endpoint
  only after the gate has held there for 2 seconds. HomeKit saw the extra
  `open` as a separate event.

## 1.2.18

- HomeKit error on a closed gate: the Home app's obstruction error is
  `obstructed` or `fault`, and on a closed gate it came from `fault`. An old
  command result (for example `camera_evidence_uncertain`) came back as a
  fault whenever later frames were unsure or something moved in front of the
  camera, until the next command. A command's result is now spent once the
  camera has seen the gate settled at an endpoint after it, and stays spent.
- A press refused because the gate was moving (`GATE_MOVING`) is no longer a
  fault.
- The add-on log now records every change of the HomeKit error flag with its
  cause (`obstructed`, and the fault reason), as `HomeKit error flag: ...`.
- The UniFi Protect section shows only the person, vehicle and pet detections,
  replacing the raw entity table. For each: detected now or clear, last
  detected (local time and how long ago) and for how long, a snapshot from
  Protect's recording just after it began, and a clip of the whole detection
  that plays as a timelapse when it is longer than 20 seconds. Still display
  only.

## 1.2.17

- Fix: `obstructed` could be true on a closed gate. It was judged while the
  last completed endpoint said OPEN, which lags a close, and it was held
  through travel. It now clears at once on any closed reading (raw,
  near-closed or confirmed) and on any travel, and is judged only on frames
  that read the gate as OPEN. The leaf stopped part-way no longer counts;
  that remains the `gate_stopped_mid_travel` fault.
- The web UI's Corridor card says "Not judged (gate not open)" unless the gate
  is open.
- The UniFi Protect section now shows the raw Home Assistant state object
  (state, last change, attributes) of every binary sensor and event entity on
  the camera's device, found automatically and refreshed once a second. The
  guessed `person_entity`/`vehicle_entity`/`animal_entity` defaults are gone;
  the options remain for adding entities from elsewhere. Still display only.

## 1.2.16

- The web UI shows the UniFi Protect person, vehicle and animal sensors for
  the gate zone ("Gate zone (UniFi Protect)"): detected or clear, and for how
  long, or "Entity not found" if a name is wrong. They are read from Home
  Assistant once a second.
- Display only, to check their accuracy first. They do not yet affect
  `obstructed`, HomeKit or any command.
- New options `person_entity`, `vehicle_entity`, `animal_entity`, defaulting
  to `binary_sensor.garage_person_detected`, `..._vehicle_detected` and
  `..._animal_detected`.

## 1.2.15

Brings back the corridor `obstructed` attribute from 1.2.11, on top of 1.2.14,
and makes it act on the gate.

- `obstructed` is `true` when the cover is open and something has stood in the
  gate corridor for 3 seconds (a car, a person large enough to count, or the
  leaf stopped part-way). It clears after 3 clear seconds. The web UI shows the
  covered share as "Corridor"; `obstruction_threshold` (default 0.20; 0
  disables) sets the bar.
- While it is `true`, a close command from Home Assistant, HomeKit or the web
  UI is refused as `OBSTRUCTED` and no pulse is sent. Open commands and the
  web UI's manual relay pulse are unaffected.
- HomeKit: `obstruction-detected` is now `obstructed` or `fault`, so the Home
  app shows the gate's obstruction error while something is in the corridor.
- New attribute `corridor_clear_since`: when the open corridor was last judged
  clear and still. Motion in the corridor resets it. The README has an
  overnight auto-close automation (00:00, 02:00, 04:00) that waits for 5 clear
  minutes.
- Unfamiliar light on an empty corridor (rain, low sun) has not been measured
  on the live camera and can read as an obstruction, which would refuse a
  close until it clears.

## 1.2.14

Built on 1.2.10. The changes in 1.2.11 to 1.2.13 (the corridor `obstructed`
attribute, and the earlier repeat-press and fault changes) are withdrawn.

- Near-endpoint readings count as the endpoint. A still gate read as almost
  open for 3 frames in a row is confirmed open; almost closed for 8 frames,
  closed. A command also completes on them. On the labelled partial frames
  this affects only the two mostly-closed and two near-open frames.
- Commands: refused while the gate is moving and for 3 seconds after any
  pulse. Accepted when the gate is stalled part-way or its state is unknown
  (previously refused as `STATE_UNKNOWN`). A gate clearly at the target is
  still left alone. Every press is judged on its own: a press no longer queues
  behind or re-pulses a moving gate, and repeated presses get no special
  treatment.
- HomeKit errors: the `fault` flag is published as the cover attribute
  `obstruction-detected`, which Home Assistant's HomeKit bridge shows as the
  gate's obstruction error. No HomeKit setup is needed. HomeKit sees `open`,
  `closed`, `opening`, `closing` and the error.
- A partial reading raises `gate_stopped_mid_travel` only after holding, still,
  for 10 seconds, so a passing frame does not flash an error in HomeKit.

## 1.2.10

- Report `opening`/`closing` again for travel the camera sees without a cover
  command (remote, physical button, web UI), then the endpoint the gate is
  confirmed at. Since 1.2.3 such a move reached Home Assistant and HomeKit as
  one state change at the very end; it is now one at the start and one at the
  end.
- Travel starts on a moving frame that no longer reads as the last completed
  endpoint, so a vehicle passing an open gate does not report `closing`. The
  direction is assumed to be away from that endpoint.
- If the gate stands still for 5 seconds without a confirmed endpoint, or
  motion outlasts the travel timeout, the cover returns to its last completed
  endpoint, as before.
- Remove the once-a-second `heartbeat` attribute added in 1.2.8. Attributes
  are published only when one changes. The HomeKit bridge pushes to HomeKit
  only when a value changes, so the heartbeat did not make background updates
  arrive; it did cost a Home Assistant state change every second.
- Command handling is unchanged: one pulse per command, and a command the
  camera contradicts for 5 seconds is still dropped.

## 1.2.9

- Drop a command the camera contradicts. If the cover shows `opening` but the
  gate stands still and closed for 5 seconds (or `closing` and it stands open),
  the command ends as `OTHER_ENDPOINT` and the cover reports the endpoint the
  camera shows. It previously showed `opening`/`closing` until the 35 second
  timeout and then fell back to the endpoint it started from.
- Drop a command when the gate stops part way for 5 seconds. It ends as
  `STOPPED_PART_WAY` and the cover returns to its last completed endpoint, with
  `fault_reason: gate_stopped_mid_travel`.
- No pulse is sent in either case. The gate is left as it is for a person to
  work, and both results are logged as warnings.
- A press from a stopped, part-way gate can run either direction on a toggle
  relay. The cover now ends on the endpoint the camera sees, not the one the
  press asked for.

## 1.2.8

- Republish the cover attributes once a second with a `heartbeat` timestamp,
  even when nothing else has changed. Each one is a Home Assistant state
  change, so the HomeKit bridge sets its target and current door state again
  from the cover. Since 1.2.6 attributes were published only on change, and a
  HomeKit tile left on Opening.../Closing... stayed there until the gate next
  changed state. Per-frame scores and recent frames are still not published.

## 1.2.7

- Restore `app/gate_controller.py` and `app/mqtt_cover.py`, which 1.2.6 was
  published without, so the app failed at startup. Behaviour is as described
  for 1.2.6.

## 1.2.6

- End `opening`/`closing` as soon as the gate has stopped at its target: two
  consecutive still frames reading the target at 0.70 confidence or more. It
  previously waited for full rolling confirmation (three frames at 0.80), and
  when that never came Home Assistant showed `closing` until the 35 second
  timeout and then fell back to the old endpoint. A successful command now sets
  the cover's endpoint directly.
- Report `opening`/`closing` only once a pulse is being sent. A press that ends
  without one (already at target, camera unsure, gate moving) no longer flashes
  `opening` -> `open`.
- Publish a short set of attributes, and only when they change. Per-frame
  scores, timestamps and recent frames made every camera frame a Home Assistant
  state change, a recorder write and a HomeKit bridge update. They remain on
  the web UI.

## 1.2.5

- A HomeKit or Home Assistant press that lands before the previous press has
  sent its pulse is no longer refused. It waits for that pulse, then pulses
  again, so every press reaches the relay. A refused press left HomeKit showing
  its own optimistic opening/closing until the next state update.

## 1.2.4

- Replace the default logging with a gate journal. Each line records something
  that happened to the gate: motion starting and stopping (with the 1 Hz / 4 Hz
  frame-rate switch), what caused it, where the gate ended up, stalls part way,
  commands and their results, cover-state changes sent to Home Assistant, camera
  outages, and an hourly summary showing the app was watching.
- Report motion this app did not command as a warning, then ask Home Assistant
  when the relay script last ran. The log then says whether Home Assistant fired
  the relay or the gate was moved by something outside it.
- Log a gate that stops partially open, or stays still without a confirmed
  endpoint, after ten seconds, and log when it clears.
- Pressing the cover again from HomeKit or Home Assistant while it shows
  opening or closing now sends another pulse instead of being refused. The
  earlier command ends as `SUPERSEDED` and the cover goes straight to the new
  direction. The web UI is unchanged.
- Never act on a retained MQTT command. It would replay on every broker or app
  reconnect and open the gate.
- Name the Home Assistant user behind web UI commands, and log refused commands.
- Silence per-request HTTP logging; collapse reference loading to one line.
- Use local time in log timestamps.

## 1.2.3

- Remove all automatic gate recovery and command retries; each request sends at most one pulse.
- Hold the last completed cover state for physical-button and Ingress travel.
- Report opening/closing only for commands from the Home Assistant cover integration used by HomeKit.
- Widen the default endpoint travel tolerance from 0.08 to 0.10.

## 1.2.2

- Report camera-detected manual opening and closing to Home Assistant and HomeKit.
- Reduce stationary partial-stall retries to five seconds.
- Recover a stationary partial gate after five continuous seconds towards the
  opposite of its last confirmed endpoint, once per departure with a maximum
  of three attempts. Movement, uncertain frames, and camera outages reset the timer.

## 1.2.1

- Fix a gate left just short of open confirming OPEN. Region similarity and
  travel both read a nearly-open leaf as fully open, so the cover said `open`,
  no fault was raised, and the partial-stall recovery never engaged.
- OPEN now also requires the columns beside the parked leaf to match an open
  gate (`open_clearance_minimum`, default 0.50; 0 disables). A leaf stopped
  short stands exactly there. Only OPEN is ever downgraded, to PARTIALLY_OPEN
  at 0.70 confidence or above so a stranded gate stays commandable.
- Partials read as an endpoint fall from 4/11 to 1/11 (`Night-partial1`, dusk
  lighting, still reads OPEN). Every open frame held out of calibration still
  clears the check, at 0.64 or above. Endpoint results are unchanged.
- Publish `clearance` in the status payload and print it from `tools.classify`,
  so the threshold can be checked against live frames.

## 1.2.0

Tuned for a stable week of real use: steady when it is sure, `unknown` when it
is not, and always operable by hand.

- Add hysteresis to rolling confirmation. A confirmation is acquired on three
  strong frames and held while two frames still merely agree, so a stationary
  gate whose confidence wobbles across the threshold no longer flaps between its
  position and `unknown`. Motion is the exception and drops it at once, because
  a moving gate is genuinely changing position.
- Add a manual relay pulse. Camera verification can leave the state unknown, and
  refusing every command then left no way to work the gate. The Ingress page now
  has a clearly labelled toggle that works regardless of gate state, claims no
  target and verifies nothing. It still refuses to fire while the gate is
  moving, and it is not recorded as a fault.
- Publish retained MQTT topics only when they change, so a steady gate no longer
  rewrites state and availability several times a second.

## 1.1.14

- Add `python -m tools.classify --validate`, which scores the reference set and
  states whether `endpoint_travel_veto` is safe to enable. It reports in-set
  endpoint confirmation, leave-one-out per class, and which partial frames still
  read as an endpoint, then prints PASS or HOLD.
- Leave-one-out is the acceptance criterion because every reference-matching
  method tried scores near perfectly in-set and collapses when held out. Three
  lighting conditions per class is enough to memorise lighting, not to
  generalise. A corridor-clear measure scored 100% on all three open references
  and 87.9% on the most-open partial, an apparently clean 12-point separation,
  but held-out `IR-open` scored 61.7% and the separation inverted to -26 points.

## 1.1.13

- Fix a plainly closed gate reporting `unknown`. Region similarity scores a
  closed gate confidently closed but often with too thin a margin to clear the
  0.80 confirmation threshold, so the entity never confirmed. `IR-closed`, a
  reference frame in its own set, scored 0.54.
- Use measured travel as independent corroboration. Travel near zero requires
  the whole corridor to read as gate, which only a fully closed gate does, so it
  can confirm CLOSED. The reverse does not hold: travel near one only means "not
  like a closed reference", which a partly open gate triggers whenever its slats
  fall out of phase, so OPEN is never promoted - only strengthened. Disable with
  `endpoint_travel_corroboration`.
- All six endpoint references now reach the confirmation threshold, up from
  five. Partial behaviour is unchanged.
- Square the gate polygon into a parallelogram. A rigid leaf sweeping a straight
  opening projects to parallel edges; the derived corner splayed right.
- Add `gate_polygon` to the options, so the corridor can be retuned from the
  add-on configuration without a rebuild. Corners are `"x,y"` pairs in
  1280x720 camera coordinates, ordered top-left, top-right, bottom-right,
  bottom-left, and the Ingress page draws the result.

## 1.1.12

- Correct three mislabelled frames added in 1.1.11. All three are partially
  open, not endpoints, and are moved to `references/partial`. The endpoint set
  is back to three open and three closed frames.
- Tighten `GATE_POINTS` to the gate travel corridor, derived from what changes
  between the closed and open references across all three lighting conditions.
  The old polygon reached into the road, so passing vehicles, the crane and
  driveway shadows were measured as though they were the gate.
- Travel leave-one-out improves from 3/6 to 5/6. Open references now generalise
  with no failures; one closed reference still fails. The veto stays disabled
  until that reaches zero.

## 1.1.11

- Add three endpoint references captured at times the set did not cover: an
  afternoon closed gate under dappled tree shadow, a late-night closed gate,
  and an afternoon open gate. A vehicle crossing the open gateway is added to
  the held-out partial folder.
- These were found by running real frames through `tools/classify.py`. Both
  closed frames were previously reported as `PARTIALLY_OPEN`, so the cover
  state read `unknown` for a fully closed gate in the afternoon and at night.
  The scene changes more with sun angle than with gate position, and the
  reference set did not cover those angles.
- Coverage measured on those six frames improves from 4/6 to 5/6, travel
  leave-one-out from 3/6 to 6/9, and detected partials from 4/8 to 5/9.
  Travel leave-one-out now fails only on closed references; open generalises
  cleanly.

## 1.1.10

- Add `tools/classify.py`, which runs any image through the production pipeline
  and reports the vision position, measured travel and resulting cover state.
  `--annotate` draws the detected leading edge over the frame, and `--expect`
  turns a folder of labelled frames into a pass/fail check.
- Decode frames adaptively. Halving is skipped when it would take a frame below
  a usable working width, so reference captures smaller than the live camera
  feed are no longer calibrated at a third of the detail the camera provides.
  Full-size camera frames are still halved for CPU and memory.

## 1.1.9

- Replace the reference set with six labelled frames covering day, IR and night
  at both endpoints, plus eight labelled partial frames held out for testing.
- Fix two bugs in the 1.1.8 travel measure that only appeared once references
  spanned several lighting conditions. Open references were averaged while
  closed references were maximised over; averaging a day frame with an IR frame
  produces a profile matching neither, and a genuinely open gate at night
  measured 0% travel. The leading edge also took the rightmost matching run
  anywhere in the region, so a fence post at the far side pinned it to fully
  closed. References are now maximised over individually and the edge is the end
  of the leaf's contiguous run.
- Disable the endpoint travel veto by default. Leave-one-out over the reference
  set shows travel does not generalise to unseen lighting: a held-out daytime
  CLOSED frame measures fully open, because the comparison is a lighting-matched
  nearest neighbour rather than a geometric one. Left enabled it would downgrade
  a genuinely closed gate to PARTIALLY_OPEN and let a CLOSE command pulse an
  already-closed gate back open. Enable with `endpoint_travel_veto` once the
  reference set covers more conditions.
- Travel is still measured every frame and published as the `travel` attribute
  so coverage can be assessed from real data.

## 1.1.8

- Fix a state error where a gate stopped short of its endpoint was reported as
  fully OPEN. Region similarity saturates long before travel completes: a gate
  at 82% travel scored OPEN at 0.94 confidence, and the gap between 90% and
  100% travel was about 0.01 - far inside day/night variation, so no threshold
  could separate them.
- Add `GateTravel`, which measures the panel's leading edge per column and
  reports travel from 0.0 (closed) to 1.0 (fully open). Both endpoints of the
  existing reference set, including the night frame, measure exactly 0% and 100%.
- Use travel to veto a claimed endpoint that travel does not support. It can
  only downgrade OPEN or CLOSED to PARTIALLY_OPEN and never invents an endpoint.
  Confidence stays at or above 0.70 so a stranded gate remains commandable and
  the existing partial-stall recovery pulse can now actually engage.
- Add `endpoint_travel_tolerance` (default 0.08) to tune endpoint strictness.
- Decode camera frames at half size: 6.2 MB per frame down to 1.6 MB, and about
  28% less CPU per frame. The gate polygon scales from the frame dimensions, so
  geometry is unaffected.
- Cap OpenCV at two threads; it defaulted to one per core and thrashed.
- Show measured gate travel on the debug page.

## 1.1.7

- Remove all Home Assistant icon-selection logic. The app no longer publishes an
  icon or maps states to `mdi:boom-gate*`; Home Assistant owns presentation.
- Add `get_effective_cover_state()` as the single source of truth, emitting only
  the valid cover states `open`, `closed`, `opening`, `closing`, and `unknown`.
- Publish `opening`/`closing` the moment a command is accepted, without waiting
  for the next camera frame.
- Stop reusing a rolling confirmation the vision window no longer supports.
- Track availability separately, withdrawing the entity only after the camera has
  been offline for `camera_unavailable_after_seconds` (default 15).
- Expose `vision_state`, `fault`, `fault_reason`, and `target_state` as
  diagnostic attributes instead of as cover states.
- Stop advertising STOP, which the toggle relay cannot perform.
- Separate the Home Assistant state from vision and controller state on the
  debug page.

## 1.1.6

- Map the standard `cover.main_gate` entity to explicit boom-gate icons for
  closed, open, closing, and opening states.
- Use the boom-gate alert icon whenever camera availability or gate state is
  untrusted.

## 1.1.5

- Use Home Assistant's native state-aware gate icons instead of repeatedly
  changing the static MQTT discovery icon.
- Buffer terminal and unknown cover states for three seconds.
- Ignore camera availability dropouts shorter than three seconds.

## 1.1.4

- Rename the app to Vision Gate Controller.
- Hold directional gate icons through brief vision outliers and require a
  three-second stable state before switching to a terminal or alert icon.

## 1.1.3

- Publish the app through a Home Assistant app repository.
- Add an automatically built GHCR container image.

## 1.1.2

- Provide MQTT cover discovery, camera verification, bounded retries, and an
  Ingress control dashboard.
