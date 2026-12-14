const elements = {
  availability: document.querySelector("#availability"),
  cameraStatus: document.querySelector("#camera-status"),
  frame: document.querySelector("#camera-frame"),
  coverState: document.querySelector("#cover-state"),
  visionState: document.querySelector("#vision-state"),
  controllerTarget: document.querySelector("#controller-target"),
  detected: document.querySelector("#detected-state"),
  motion: document.querySelector("#motion"),
  travel: document.querySelector("#travel"),
  obstruction: document.querySelector("#obstruction"),
  fault: document.querySelector("#fault"),
  detections: document.querySelector("#detections"),
  detectionsError: document.querySelector("#detections-error"),
  message: document.querySelector("#message"),
  buttons: [...document.querySelectorAll("button[data-target]")],
  pulse: document.querySelector("#pulse-button"),
  zoneLearn: document.querySelector("#zone-learn-button"),
};

let lastFrameTime = null;

function endpoint(path) {
  return new URL(path, window.location.href).toString();
}

function setControlsDisabled(disabled) {
  for (const button of elements.buttons) button.disabled = disabled;
}

function setPulseDisabled(disabled) {
  elements.pulse.disabled = disabled;
}

function elapsed(since) {
  if (!since) return "";
  const seconds = Math.max(0, Math.round((Date.now() - Date.parse(since)) / 1000));
  if (seconds < 90) return `${seconds} s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  return `${Math.round(seconds / 3600)} h`;
}

function localTime(iso) {
  return iso ? new Date(iso).toLocaleString() : "";
}

function duration(start, end) {
  const seconds = Math.max(0, Math.round((Date.parse(end) - Date.parse(start)) / 1000));
  return seconds < 90 ? `${seconds} s` : `${Math.round(seconds / 60)} min`;
}

// One card per detection, built once and updated in place, so the snapshot
// and a playing clip are not reloaded every second.
const detectionCards = {};

function detectionCard(kind, label) {
  if (detectionCards[kind]) return detectionCards[kind];
  const card = document.createElement("article");
  card.className = "detection-card";
  card.innerHTML = `
    <header><h3></h3><span class="detection-state"></span></header>
    <p class="detection-when"></p>
    <img class="detection-snapshot" alt="" hidden>
    <video class="detection-clip" controls muted playsinline hidden></video>
    <div class="detection-actions">
      <button type="button" class="detection-play" hidden>Play clip</button>
      <span class="detection-note"></span>
    </div>`;
  card.querySelector("h3").textContent = label;
  const parts = {
    card,
    state: card.querySelector(".detection-state"),
    when: card.querySelector(".detection-when"),
    image: card.querySelector(".detection-snapshot"),
    video: card.querySelector(".detection-clip"),
    play: card.querySelector(".detection-play"),
    note: card.querySelector(".detection-note"),
    lastOn: null,
  };
  parts.image.addEventListener("error", () => {
    parts.image.hidden = true;
    parts.note.textContent = "Snapshot unavailable from UniFi Protect";
  });
  parts.play.addEventListener("click", () => {
    parts.note.textContent = "Fetching clip from UniFi Protect…";
    parts.video.hidden = false;
    parts.video.src = endpoint(`api/detections/${kind}/clip?t=${encodeURIComponent(parts.lastOn)}`);
    parts.video.play().catch(() => {});
  });
  parts.video.addEventListener("loadedmetadata", () => {
    // A long detection plays as a timelapse of about 20 seconds.
    const rate = parts.video.duration > 20 ? Math.min(16, parts.video.duration / 20) : 1;
    parts.video.playbackRate = rate;
    parts.note.textContent = rate > 1 ? `Playing at ${rate.toFixed(1)}×` : "";
  });
  parts.video.addEventListener("error", () => {
    parts.note.textContent = "Clip unavailable from UniFi Protect";
  });
  elements.detections.append(card);
  detectionCards[kind] = parts;
  return parts;
}

function renderDetections(detections) {
  const data = detections || {};
  for (const item of data.kinds || []) {
    const parts = detectionCard(item.kind, item.label);
    const on = item.state === "on";
    parts.card.classList.toggle("detected", on);
    parts.state.textContent = item.error ? "Unavailable" : on ? "Detected now" : "Clear";
    parts.state.title = item.entity_id || "";
    if (item.error) {
      parts.when.textContent = item.error;
    } else if (!item.last_on) {
      parts.when.textContent = "No detection in the last 7 days";
    } else {
      const lasted = item.last_off ? `, for ${duration(item.last_on, item.last_off)}` : ", still detected";
      parts.when.textContent = `Last detected ${localTime(item.last_on)} (${elapsed(item.last_on)} ago)${lasted}`;
    }
    if (item.last_on !== parts.lastOn) {
      parts.lastOn = item.last_on;
      parts.video.removeAttribute("src");
      parts.video.load();
      parts.video.hidden = true;
      parts.note.textContent = "";
      parts.image.hidden = !item.last_on;
      if (item.last_on) {
        parts.image.src = endpoint(`api/detections/${item.kind}/snapshot?t=${encodeURIComponent(item.last_on)}`);
      }
    }
    parts.play.hidden = !item.last_on || !item.last_off;
  }
  elements.detectionsError.textContent = data.error || "";
}

function render(status) {
  renderDetections(status.detections);
  const available = Boolean(status.available);
  const busy = Boolean(status.is_moving || status.controller_active);
  elements.availability.textContent = available ? "Available" : "Unavailable";
  elements.availability.classList.toggle("offline", !available);
  elements.cameraStatus.textContent = status.camera_online ? "Online" : "Offline";
  // The cover state is what Home Assistant shows. The rest is diagnostics.
  elements.coverState.textContent = available ? status.cover_state || "unknown" : "unavailable";
  elements.visionState.textContent = status.vision_state || "UNKNOWN";
  elements.controllerTarget.textContent = status.target_state || "None";
  elements.detected.textContent = status.raw_state || "UNKNOWN";
  elements.motion.textContent = status.is_moving ? "Moving" : "Stationary";
  elements.travel.textContent =
    status.travel === null || status.travel === undefined
      ? "Unknown"
      : `${Math.round(status.travel * 100)}% open`;
  const learned = `${status.zone_learned ?? 0} learned empty pictures`;
  const changed = (value) => `${(value * 100).toFixed(1)}% of the zone unlike empty`;
  elements.obstruction.textContent =
    status.obstruction === null || status.obstruction === undefined
      ? `Not watched (gate not open) · ${learned}`
      : status.obstructed
        ? status.obstruction_cause && status.obstruction_cause !== "zone"
          ? `Obstructed: ${status.obstruction_cause} (UniFi Protect) · ${changed(status.obstruction)}`
          : `Obstructed · ${changed(status.obstruction)} · ${learned}`
        : `Clear · ${changed(status.obstruction)} · ${learned}`;
  elements.zoneLearn.disabled = status.obstruction === null || status.obstruction === undefined;
  elements.fault.textContent = status.fault ? status.fault_reason || "Fault" : "None";
  setControlsDisabled(!available || busy);
  // The override stays live whenever the gate is not already moving.
  setPulseDisabled(Boolean(status.is_moving || status.controller_active));

  if (status.last_camera_frame_time && status.last_camera_frame_time !== lastFrameTime) {
    lastFrameTime = status.last_camera_frame_time;
    elements.frame.src = `${endpoint("api/frame")}?at=${encodeURIComponent(lastFrameTime)}`;
  }
}

async function refresh() {
  try {
    const response = await fetch(endpoint("api/status"), { cache: "no-store" });
    if (!response.ok) throw new Error(`Status request failed (${response.status})`);
    render(await response.json());
    if (elements.message.dataset.error === "connection") elements.message.textContent = "";
  } catch (error) {
    elements.availability.textContent = "Unavailable";
    elements.availability.classList.add("offline");
    setControlsDisabled(true);
    setPulseDisabled(true);
    elements.message.dataset.error = "connection";
    elements.message.textContent = error.message;
  }
}

async function requestGate(target) {
  setControlsDisabled(true);
  elements.message.textContent = `Requesting ${target.toLowerCase()}…`;
  try {
    const response = await fetch(endpoint(`api/request/${target}`), { method: "POST" });
    const body = await response.json();
    if (!response.ok) throw new Error(body.detail || `Request failed (${response.status})`);
    elements.message.textContent = `${target === "OPEN" ? "Open" : "Close"} request accepted`;
  } catch (error) {
    elements.message.textContent = error.message;
  } finally {
    await refresh();
  }
}

async function sendPulse() {
  setControlsDisabled(true);
  setPulseDisabled(true);
  elements.message.textContent = "Sending relay pulse…";
  try {
    const response = await fetch(endpoint("api/pulse"), { method: "POST" });
    const body = await response.json();
    if (!response.ok) throw new Error(body.detail || `Pulse failed (${response.status})`);
    elements.message.textContent = "Relay pulse sent; result is not verified";
  } catch (error) {
    elements.message.textContent = error.message;
  } finally {
    await refresh();
  }
}

for (const button of elements.buttons) {
  button.addEventListener("click", () => requestGate(button.dataset.target));
}
elements.pulse.addEventListener("click", sendPulse);

async function learnZone() {
  if (!window.confirm("Only if nothing is in the pink zone right now: learn this as the empty zone?")) return;
  elements.zoneLearn.disabled = true;
  try {
    const response = await fetch(endpoint("api/zone/learn"), { method: "POST" });
    const body = await response.json();
    if (!response.ok) throw new Error(body.detail || `Learning failed (${response.status})`);
    elements.message.textContent = `Empty zone learned (${body.zone_learned} learned pictures)`;
  } catch (error) {
    elements.message.textContent = error.message;
  } finally {
    await refresh();
  }
}
elements.zoneLearn.addEventListener("click", learnZone);

refresh();
window.setInterval(refresh, 250);
