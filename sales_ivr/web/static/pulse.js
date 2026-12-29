const pulseFab = document.getElementById("pulseFab");
const pulsePanel = document.getElementById("pulsePanel");
const pulseGate = document.getElementById("pulseGate");
const pulsePassword = document.getElementById("pulsePassword");
const pulseError = document.getElementById("pulseError");
const pulseBody = document.getElementById("pulseBody");
const pulseClose = document.getElementById("pulseClose");
const pulseStats = document.getElementById("pulseStats");
const pulseAgents = document.getElementById("pulseAgents");
const pulseRecent = document.getElementById("pulseRecent");

// Kept in memory only, so it is gone when the page closes.
let adminPassword = null;
let pulseTimer = null;

function money(amount) {
  const value = Number(amount) || 0;
  if (value >= 0.01) return `$${value.toFixed(2)}`;
  if (value === 0) return "$0.00";
  return `$${value.toFixed(6)}`;
}

function openPulse() {
  pulsePanel.hidden = false;
  if (adminPassword) {
    loadPulse(adminPassword);
    return;
  }
  pulseBody.hidden = true;
  pulseGate.hidden = false;
  pulsePassword.focus();
}

function closePulse() {
  pulsePanel.hidden = true;
  if (pulseTimer) {
    clearInterval(pulseTimer);
    pulseTimer = null;
  }
}

async function loadPulse(password) {
  const response = await fetch("/api/admin/pulse", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password }),
  });
  if (response.status === 401) {
    adminPassword = null;
    pulseBody.hidden = true;
    pulseGate.hidden = false;
    pulseError.hidden = false;
    return;
  }
  if (!response.ok) {
    throw new Error(
      response.status === 404 ? "Pulse is not enabled on this server." : "Pulse could not load."
    );
  }
  adminPassword = password;
  pulseError.hidden = true;
  pulseGate.hidden = true;
  pulseBody.hidden = false;
  renderPulse(await response.json());
  if (!pulseTimer) {
    pulseTimer = setInterval(() => {
      if (adminPassword && !pulsePanel.hidden) loadPulse(adminPassword).catch(() => {});
    }, 8000);
  }
}

function renderPulse(data) {
  const cards = [
    ["Calls", data.call_count],
    ["Cost", money(data.cost_usd) + (data.unpriced_calls ? ` + ${data.unpriced_calls} unpriced` : "")],
    ["Tokens", data.total_tokens],
    ["Prompt / completion", `${data.prompt_tokens} / ${data.completion_tokens}`],
    ["Avg latency", `${data.avg_latency_ms} ms`],
    ["P95 latency", `${data.p95_latency_ms} ms`],
  ];
  pulseStats.innerHTML = cards
    .map(([label, value]) => `<div class="pulse-stat"><span>${label}</span><strong>${value}</strong></div>`)
    .join("");

  if (!data.agents.length) {
    pulseAgents.innerHTML = `<p class="pulse-empty">No AI calls yet. Start a quote and usage will show up here.</p>`;
    pulseRecent.innerHTML = "";
    return;
  }

  pulseAgents.innerHTML = `<table class="pulse-table">
    <thead><tr><th>Agent</th><th>Calls</th><th>Tokens</th><th>Cost</th><th>Latency</th></tr></thead>
    <tbody>
      ${data.agents
        .map(
          (agent) => `<tr>
            <td>${escapeHtml(agent.agent_name)}</td>
            <td>${agent.calls}</td>
            <td>${agent.prompt_tokens}/${agent.completion_tokens}</td>
            <td>${money(agent.cost_usd)}</td>
            <td>${agent.avg_latency_ms} ms</td>
          </tr>`
        )
        .join("")}
    </tbody>
  </table>`;

  pulseRecent.innerHTML = `<table class="pulse-table">
    <thead><tr><th>When</th><th>Agent</th><th>Model</th><th>Tokens</th><th>Cost</th></tr></thead>
    <tbody>
      ${data.recent
        .map((call) => {
          const when = new Date(call.at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
          return `<tr>
            <td>${when}</td>
            <td>${escapeHtml(call.agent_name)}</td>
            <td>${escapeHtml(call.model)}</td>
            <td>${call.total_tokens}</td>
            <td>${money(call.cost_usd)}</td>
          </tr>`;
        })
        .join("")}
    </tbody>
  </table>`;
}

// Staff open the panel at /#pulse. Visitors never see the button.
function showPulseButton() {
  pulseFab.hidden = window.location.hash !== "#pulse";
}
window.addEventListener("hashchange", showPulseButton);
showPulseButton();

pulseFab.addEventListener("click", () => {
  if (pulsePanel.hidden) openPulse();
  else closePulse();
});

pulseClose.addEventListener("click", closePulse);

pulseGate.addEventListener("submit", async (event) => {
  event.preventDefault();
  pulseError.hidden = true;
  try {
    await loadPulse(pulsePassword.value);
  } catch (err) {
    pulseError.hidden = false;
    pulseError.textContent = err.message;
  }
});
