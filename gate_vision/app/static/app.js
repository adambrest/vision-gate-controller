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
  message: document.querySelector("#message"),
  buttons: [...document.querySelectorAll("button[data-target]")],
  pulse: document.querySelector("#pulse-button"),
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

const DETECTION_TEXT = {
  on: "Detected",
  off: "Clear",
  unavailable: "Unavailable",
  unknown: "Unknown",
  not_found: "Entity not found",
  error: "Read failed",
};

function renderDetections(detections) {
  const items = detections || [];
  if (!items.length) {
    elements.detections.textContent = "No Protect sensors configured";
    return;
  }
  // Rebuilt each refresh; three small cards.
  elements.detections.replaceChildren(
    ...items.map((item) => {
      const card = document.createElement("article");
      card.classList.toggle("detected", Boolean(item.detected));
      const label = document.createElement("span");
      label.textContent = item.kind;
      label.title = item.entity;
      const value = document.createElement("strong");
      const text = item.state === null ? "Waiting" : DETECTION_TEXT[item.state] || item.state;
      const age = item.state === "on" || item.state === "off" ? elapsed(item.since) : "";
      value.textContent = age ? `${text} · ${age}` : text;
      const entity = document.createElement("small");
      entity.textContent = item.entity;
      card.append(label, value, entity);
      return card;
    }),
  );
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
  elements.obstruction.textContent =
    status.obstruction === null || status.obstruction === undefined
      ? "Unknown"
      : `${status.obstructed ? "Obstructed" : "Clear"} (${Math.round(status.obstruction * 100)}% covered)`;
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

refresh();
window.setInterval(refresh, 250);
