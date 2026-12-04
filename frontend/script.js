const STAGES = [
  "validating",
  "creating",
  "health",
  "switching",
  "monitoring",
  "completed",
  "failed",
];

const stageIndex = (s) => {
  const i = STAGES.indexOf(s);
  return i >= 0 ? i : 0;
};

let editor;
let defaultSource = "";
let savedSource = "";
let ws;
let autoTimer = null;
let pendingConfirm = null;

const el = (id) => document.getElementById(id);

function apiBaseSameOrigin() {
  return window.location.origin;
}

function clientApiUrl() {
  if (window.location.port === "8081") {
    return `${window.location.origin}/api/data`;
  }
  return `${apiBaseSameOrigin()}/client/api/data`;
}

function connectWs() {
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  const host = window.location.host;
  ws = new WebSocket(`${proto}://${host}/ws`);
  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.type === "state") applyState(msg.state);
    if (msg.type === "log") appendLog(msg.entry);
    if (msg.type === "deployment_stage") updateStage(msg.stage, msg.message, msg.level);
  };
  ws.onclose = () => setTimeout(connectWs, 1500);
}

async function bootstrap() {
  const res = await fetch(`${apiBaseSameOrigin()}/api/default-source`);
  const data = await res.json();
  defaultSource = data.source || "";
  savedSource = defaultSource;

  editor = CodeMirror.fromTextArea(el("codeEditor"), {
    mode: "python",
    theme: "material-darker",
    lineNumbers: true,
    lineWrapping: true,
    indentUnit: 4,
    tabSize: 4,
    viewportMargin: Infinity,
  });
  editor.setValue(defaultSource);
  editor.on("change", onEditorChange);

  connectWs();

  const stateRes = await fetch(`${apiBaseSameOrigin()}/api/state`);
  const state = await stateRes.json();
  applyState(state);

  el("resetBtn").addEventListener("click", () => {
    editor.setValue(defaultSource);
    savedSource = defaultSource;
    setUnsaved(false);
  });

  el("deployBtn").addEventListener("click", onDeploy);
  el("rollbackBtn").addEventListener("click", onRollback);
  el("restartBtn").addEventListener("click", onRestart);
  el("sendBtn").addEventListener("click", sendClientRequest);
  el("autoRequest").addEventListener("change", toggleAuto);
  el("logFilter").addEventListener("change", renderLogs);
  el("confirmCancel").addEventListener("click", () => el("confirmDialog").close());
  el("confirmOk").addEventListener("click", () => {
    el("confirmDialog").close();
    if (pendingConfirm) pendingConfirm();
    pendingConfirm = null;
  });
}

function onEditorChange() {
  setUnsaved(editor.getValue() !== savedSource);
}

function setUnsaved(flag) {
  el("unsavedBadge").hidden = !flag;
}

function updateStage(stage, message, level) {
  const box = el("deployProgress");
  if (!stage || stage === "completed" || stage === "failed") {
    if (stage === "completed" || stage === "failed") {
      el("progressLabel").textContent = message || stage;
      el("progressFill").style.width = "100%";
      if (stage === "failed") el("progressFill").style.background = "var(--accent-red)";
      else el("progressFill").style.background = "var(--accent-green)";
      setTimeout(() => {
        box.hidden = true;
        el("progressFill").style.width = "0%";
        el("progressFill").style.background = "var(--primary)";
      }, 2200);
    }
    return;
  }
  box.hidden = false;
  const idx = stageIndex(stage);
  const pct = Math.min(92, ((idx + 1) / (STAGES.length - 2)) * 100);
  el("progressLabel").textContent = message || stage;
  el("progressFill").style.width = `${pct}%`;
  if (level === "error") el("progressFill").style.background = "var(--accent-red)";
}

async function onDeploy() {
  el("deployStatus").textContent = "";
  el("deployStatus").className = "status-line";
  el("deployBtn").disabled = true;
  updateStage("validating", "Validating code");
  try {
    const res = await fetch(`${apiBaseSameOrigin()}/api/deploy`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: editor.getValue() }),
    });
    const data = await res.json();
    if (data.ok) {
      savedSource = editor.getValue();
      setUnsaved(false);
      el("deployStatus").textContent = "Deployment succeeded.";
      el("deployStatus").className = "status-line ok";
      updateStage("completed", "Deployment completed");
    } else {
      el("deployStatus").textContent = data.error || "Deployment failed.";
      el("deployStatus").className = "status-line error";
      updateStage("failed", data.error || "Deployment failed", "error");
    }
  } catch (err) {
    el("deployStatus").textContent = String(err);
    el("deployStatus").className = "status-line error";
    updateStage("failed", "Deployment failed", "error");
  } finally {
    el("deployBtn").disabled = false;
  }
}

function onRestart() {
  openConfirm(
    "Restart everything to default? All instances will be removed and Blue v1 will be recreated.",
    async () => {
      el("restartBtn").disabled = true;
      el("deployStatus").textContent = "";
      el("deployStatus").className = "status-line";
      try {
        const res = await fetch(`${apiBaseSameOrigin()}/api/restart`, { method: "POST" });
        const data = await res.json();
        if (!data.ok) {
          el("deployStatus").textContent = data.error || "Restart failed";
          el("deployStatus").className = "status-line error";
          return;
        }
        if (data.source) {
          defaultSource = data.source;
          editor.setValue(defaultSource);
          savedSource = defaultSource;
          setUnsaved(false);
        }
        el("deployStatus").textContent = "Restarted to default.";
        el("deployStatus").className = "status-line ok";
        updateRouteVisual("blue");
        el("responseBox").textContent = "{}";
      } catch (err) {
        el("deployStatus").textContent = String(err);
        el("deployStatus").className = "status-line error";
      } finally {
        el("restartBtn").disabled = false;
      }
    },
  );
}

function onRollback() {
  openConfirm("Rollback production traffic to the previous healthy version?", async () => {
    const res = await fetch(`${apiBaseSameOrigin()}/api/rollback`, { method: "POST" });
    const data = await res.json();
    if (!data.ok) {
      el("deployStatus").textContent = data.error || "Rollback failed";
      el("deployStatus").className = "status-line error";
    } else {
      el("deployStatus").textContent = "Rollback completed.";
      el("deployStatus").className = "status-line ok";
    }
  });
}

function openConfirm(text, onOk) {
  el("confirmText").textContent = text;
  pendingConfirm = onOk;
  el("confirmDialog").showModal();
}

let logBuffer = [];

function applyState(state) {
  if (!state) return;
  if (state.default_source && !defaultSource) {
    defaultSource = state.default_source;
    editor.setValue(defaultSource);
    savedSource = defaultSource;
  }

  renderInstances(state.instances || []);
  el("rollbackBtn").disabled = !state.rollback_available || state.deployment_busy;
  el("deployBtn").disabled = !!state.deployment_busy;
  el("restartBtn").disabled = !!state.deployment_busy;

  if (state.monitor_remaining > 0) {
    el("monitorPill").hidden = false;
    el("monitorCount").textContent = `${state.monitor_remaining}s`;
  } else {
    el("monitorPill").hidden = true;
  }

  if (state.last_deployment_status) {
    const isErr = state.last_deployment_status.toLowerCase().includes("fail");
    el("deployStatus").textContent = state.last_deployment_status;
    el("deployStatus").className = `status-line ${isErr ? "error" : "ok"}`;
  }

  const active = (state.instances || []).find((i) => i.traffic);
  if (active) {
    updateRouteVisual(active.environment);
  }

  logBuffer = state.logs || [];
  syncLogFilter(state.instances || []);
  renderLogs();
}

function renderInstances(instances) {
  const grid = el("instancesGrid");
  grid.innerHTML = "";
  instances
    .filter((i) => i.phase !== "terminated")
    .forEach((inst) => {
      const card = document.createElement("article");
      card.className = `instance-card env-${inst.environment}`;
      const healthClass = inst.health === "healthy" ? "badge-ok" : inst.health === "unhealthy" ? "badge-error" : "badge-warn";
      const phaseClass = inst.traffic ? "badge-blue" : "badge";
      const canTerminate = !(inst.traffic && inst.health === "healthy");
      card.innerHTML = `
        <div class="instance-top">
          <div class="instance-id">${inst.instance_id}</div>
          <div class="instance-badges">
            <span class="badge ${inst.environment === "blue" ? "badge-blue" : "badge-green"}">${inst.environment}</span>
            <span class="badge ${healthClass}">${inst.health}</span>
            <span class="badge ${phaseClass}">${inst.phase}</span>
            ${inst.traffic ? '<span class="badge badge-ok">traffic</span>' : ""}
          </div>
        </div>
        <div class="instance-footer">
          <p class="instance-stats">
            <span>v<strong>${inst.version}</strong></span>
            <span class="stat-sep">·</span>
            <span>${inst.docker_status}</span>
            <span class="stat-sep">·</span>
            <span>${inst.request_count} req</span>
            <span class="stat-sep">·</span>
            <span>${inst.created_at}</span>
          </p>
          <div class="instance-actions">
            <button class="btn btn-ghost btn-logs" data-id="${inst.instance_id}">Logs</button>
            <button class="btn btn-outline btn-term" data-id="${inst.instance_id}" ${canTerminate ? "" : "disabled"}>End</button>
          </div>
        </div>
      `;
      grid.appendChild(card);
    });

  grid.querySelectorAll(".btn-logs").forEach((btn) => {
    btn.addEventListener("click", () => {
      el("logFilter").value = btn.dataset.id;
      renderLogs();
    });
  });

  grid.querySelectorAll(".btn-term").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.id;
      openConfirm(`Terminate instance ${id}?`, async () => {
        const res = await fetch(`${apiBaseSameOrigin()}/api/terminate`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ instance_id: id }),
        });
        const data = await res.json();
        if (!data.ok) {
          el("deployStatus").textContent = data.error || "Terminate failed";
          el("deployStatus").className = "status-line error";
        }
      });
    });
  });
}

function syncLogFilter(instances) {
  const select = el("logFilter");
  const current = select.value;
  const options = ['<option value="all">All instances</option>'];
  instances.forEach((i) => {
    options.push(`<option value="${i.instance_id}">${i.instance_id}</option>`);
  });
  select.innerHTML = options.join("");
  if ([...select.options].some((o) => o.value === current)) select.value = current;
}

function appendLog(entry) {
  logBuffer.push(entry);
  if (logBuffer.length > 500) logBuffer = logBuffer.slice(-400);
  renderLogs();
}

function renderLogs() {
  const filter = el("logFilter").value;
  const stream = el("logStream");
  const lines = logBuffer
    .filter((e) => filter === "all" || e.instance_id === filter)
    .slice(-120);
  stream.innerHTML = lines
    .map((e) => {
      const level = e.level === "error" ? "error" : e.level === "warn" ? "warn" : "ok";
      const text =
        e.type === "event"
          ? `[${e.timestamp}] ${e.message}${e.instance_id ? ` · ${e.instance_id}` : ""}`
          : `[${e.timestamp}] ${e.instance_id} ${e.method || ""} ${e.endpoint || ""} - ${e.status} (${e.response_time_ms ?? "-"}ms)`;
      return `<div class="log-line ${level}">${escapeHtml(text)}</div>`;
    })
    .join("");
  stream.scrollTop = stream.scrollHeight;
}

function escapeHtml(s) {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function updateRouteVisual(environment) {
  const dot = el("routeDot");
  const blue = el("chipBlue");
  const green = el("chipGreen");
  blue.classList.toggle("active", environment === "blue");
  green.classList.toggle("active", environment === "green");
  dot.classList.toggle("to-green", environment === "green");
}

async function sendClientRequest() {
  const start = performance.now();
  el("clientConn").textContent = "Requesting";
  el("clientConn").className = "badge badge-warn";
  try {
    const res = await fetch(clientApiUrl(), { cache: "no-store" });
    const elapsed = Math.round(performance.now() - start);
    const text = await res.text();
    let json;
    try {
      json = JSON.parse(text);
    } catch {
      json = { raw: text };
    }
    el("responseBox").textContent = JSON.stringify(json, null, 2);
    el("clientStatus").textContent = String(res.status);
    el("clientLatency").textContent = `${elapsed} ms`;
    el("clientInstance").textContent = json.instance_id || "—";
    el("clientVersion").textContent = json.version || "—";
    el("clientEnv").textContent = json.environment || "—";
    if (json.environment) updateRouteVisual(json.environment);
    el("clientConn").textContent = res.ok ? "Connected" : "Degraded";
    el("clientConn").className = res.ok ? "badge badge-ok" : "badge badge-error";
  } catch (err) {
    el("clientConn").textContent = "Error";
    el("clientConn").className = "badge badge-error";
    el("responseBox").textContent = String(err);
  }
}

function toggleAuto() {
  if (el("autoRequest").checked) {
    autoTimer = setInterval(sendClientRequest, 2500);
    sendClientRequest();
  } else if (autoTimer) {
    clearInterval(autoTimer);
    autoTimer = null;
  }
}

bootstrap();