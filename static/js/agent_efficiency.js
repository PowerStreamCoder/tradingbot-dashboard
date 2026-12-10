/**
 * Agent Efficiency Measurement & Monitoring Frontend Logic
 */

let currentSymbol = "ALL";
let currentAgent = "all";
let currentWindow = 7;
let lastAgentScores = {};
let latestLoadId = 0;

let effectivenessChartInstance = null;
let parameterDriftChartInstance = null;
let latencyChartInstance = null;

const AGENT_ICONS = {
    "AgentOrchestrator": "🎯",
    "MLExitArbitrator": "🧮",
    "AdaptiveEntryAgent": "🚪",
    "AdaptivePnLAgent": "🛡️",
    "AdaptiveCoveredCallAgent": "📜",
    "AdaptiveFeedbackEngine": "🧠",
    "LearningEngine": "🔬",
    "TradeLogAuditor": "🔍"
};

document.addEventListener("DOMContentLoaded", () => {
    updateFocusControls();
    loadEfficiencyData();
    // Poll every 60 seconds
    setInterval(loadEfficiencyData, 60000);
});

function escapeHtml(value) {
    return String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

function setRefreshingState(isRefreshing, hasError = false) {
    const btn = document.getElementById("btnRefreshEfficiency");
    if (btn) {
        btn.disabled = isRefreshing;
        btn.classList.toggle("spinning", isRefreshing);
    }
    const syncText = document.getElementById("syncStatusText");
    if (syncText && !isRefreshing) {
        syncText.textContent = hasError ? "Telemetry Degraded" : "Telemetry Connected";
    }
}

async function loadEfficiencyData() {
    const requestId = ++latestLoadId;
    setRefreshingState(true);
    let hadError = false;
    try {
        const [summaryRes, alertsRes, histRes] = await Promise.all([
            fetch("/api/agent-efficiency/summary").then(r => r.ok ? r.json() : null),
            fetch("/api/agent-efficiency/alerts").then(r => r.ok ? r.json() : null),
            fetch(`/api/agent-efficiency/history?agent=${encodeURIComponent(currentAgent)}&window=${currentWindow}`).then(r => r.ok ? r.json() : null)
        ]);

        if (requestId !== latestLoadId) return;

        if (!summaryRes) {
            hadError = true;
        }

        if (summaryRes) {
            syncSymbolOptions(summaryRes.active_bots || []);
            renderSummary(summaryRes);
            lastAgentScores = summaryRes.agent_scores || {};
            renderAgentGrid(lastAgentScores);
            renderLatencyChart(summaryRes.sla_metrics || {});
        }

        if (alertsRes) {
            renderAlerts(alertsRes.alerts || []);
        }

        if (histRes) {
            renderEffectivenessChart(histRes.series || []);
        } else {
            renderEffectivenessChart([]);
        }

        const defaultBot = (summaryRes && Array.isArray(summaryRes.active_bots) && summaryRes.active_bots[0]) || "NVDA";
        const targetBot = currentSymbol !== "ALL" ? currentSymbol : defaultBot;
        updateScopePills(targetBot);

        const botRes = await fetch(`/api/agent-efficiency/bot/${encodeURIComponent(targetBot)}`).then(r => r.ok ? r.json() : null);
        if (requestId !== latestLoadId) return;

        if (botRes) {
            renderBotParameters(botRes.parameter_states || {});
            renderAuditTable(botRes.recent_actions || []);
        } else {
            hadError = true;
            renderBotParameters({});
            renderAuditTable([]);
        }
    } catch (err) {
        hadError = true;
        console.error("Error loading agent efficiency data:", err);
    } finally {
        if (requestId === latestLoadId) {
            setRefreshingState(false, hadError);
        }
    }
}

function syncSymbolOptions(activeBots) {
    const select = document.getElementById("symbolFilter");
    if (!select || !Array.isArray(activeBots) || activeBots.length === 0) return;

    const existing = Array.from(select.options).map(o => o.value);
    const expected = ["ALL", ...activeBots];
    if (existing.length === expected.length && existing.every((v, idx) => v === expected[idx])) {
        return;
    }

    const previous = currentSymbol;
    select.innerHTML = `<option value="ALL">All Active Bots</option>` +
        activeBots.map(sym => `<option value="${escapeHtml(sym)}">${escapeHtml(sym)}</option>`).join("");
    select.value = expected.includes(previous) ? previous : "ALL";
    currentSymbol = select.value;
}

function updateScopePills(targetBot) {
    const effPill = document.getElementById("effectivenessScopePill");
    if (effPill) {
        const agentLabel = currentAgent === "all" ? "All Agents" : currentAgent;
        effPill.textContent = `${agentLabel} · ${currentWindow}d`;
    }

    const botLabel = currentSymbol === "ALL" ? `${targetBot} (Default)` : currentSymbol;
    const driftPill = document.getElementById("driftScopePill");
    if (driftPill) driftPill.textContent = botLabel;
    const auditPill = document.getElementById("auditScopePill");
    if (auditPill) auditPill.textContent = botLabel;
}

function updateFocusControls() {
    const agentSelect = document.getElementById("agentFilter");
    if (agentSelect && agentSelect.value !== currentAgent) {
        const hasOption = Array.from(agentSelect.options).some(o => o.value === currentAgent);
        if (hasOption) {
            agentSelect.value = currentAgent;
        }
    }

    const clearBtn = document.getElementById("clearAgentFocusBtn");
    const focusedName = document.getElementById("focusedAgentName");
    if (clearBtn && focusedName) {
        if (currentAgent && currentAgent !== "all") {
            focusedName.textContent = currentAgent;
            clearBtn.style.display = "inline-flex";
        } else {
            clearBtn.style.display = "none";
        }
    }
}

function renderSummary(summary) {
    const healthBadge = document.getElementById("fleetHealthBadge");
    if (healthBadge) {
        healthBadge.textContent = summary.fleet_health || "UNKNOWN";
        healthBadge.className = `value font-mono ${summary.fleet_health === "HEALTHY" ? "val-positive" : "val-negative"}`;
    }

    const updatedEl = document.getElementById("lastUpdatedVal");
    if (updatedEl && summary.timestamp) {
        const tsStr = String(summary.timestamp);
        updatedEl.textContent = tsStr.length >= 19 ? tsStr.substring(11, 19) + " UTC" : tsStr;
    }

    const alpha = summary.aggregate_alpha || {};
    const scoreVal = document.getElementById("alphaScoreVal");
    if (scoreVal) {
        const rawS = Number(alpha.rolling_effectiveness ?? 0);
        const s = Number.isFinite(rawS) ? rawS : 0.0;
        scoreVal.textContent = (s >= 0 ? "+" : "") + s.toFixed(2);
        scoreVal.className = `alpha-stat-value ${s >= 0.2 ? "val-positive" : s <= -0.2 ? "val-negative" : "val-neutral"}`;
    }

    const gbEl = document.getElementById("givebackSavedVal");
    if (gbEl) {
        const gb = Number(alpha.net_giveback_saved ?? 0);
        gbEl.textContent = formatCurrency(Number.isFinite(gb) ? gb : 0);
    }

    const premEl = document.getElementById("premiumHarvestedVal");
    if (premEl) {
        const prem = Number(alpha.premium_harvested ?? 0);
        premEl.textContent = formatCurrency(Number.isFinite(prem) ? prem : 0);
    }

    const meanREl = document.getElementById("meanRVal");
    if (meanREl) {
        const meanR = Number(alpha.mean_r_multiple ?? 0);
        meanREl.textContent = (Number.isFinite(meanR) ? meanR : 0).toFixed(2) + "R";
    }

    const totalActEl = document.getElementById("totalActionsVal");
    if (totalActEl) totalActEl.textContent = Number(alpha.total_actions_evaluated || 0).toLocaleString("en-US");

    const helpedHurtEl = document.getElementById("helpedHurtVal");
    if (helpedHurtEl) {
        const helped = Number(alpha.helped_actions || 0);
        const hurt = Number(alpha.hurt_actions || 0);
        helpedHurtEl.innerHTML = `<span class="val-positive">${helped}</span> / <span class="${hurt > 0 ? "val-negative" : ""}">${hurt}</span>`;
    }
}

function renderAlerts(alerts) {
    const container = document.getElementById("alertsContainer");
    if (!container) return;

    if (!alerts || alerts.length === 0) {
        container.style.display = "none";
        container.innerHTML = "";
        return;
    }

    container.style.display = "flex";
    container.innerHTML = alerts.map(a => {
        const sev = escapeHtml(a.severity || "WARNING");
        const sevClass = String(a.severity || "warning").toLowerCase();
        return `
            <div class="alert-badge-item ${escapeHtml(sevClass)}">
                <span>🚨</span>
                <div>
                    <strong>[${sev}] ${escapeHtml(a.agent)}:</strong> ${escapeHtml(a.message)}
                    <span style="opacity: 0.7; font-size: 0.75rem; margin-left: 8px;">${escapeHtml((a.timestamp || "").substring(11, 19))}</span>
                </div>
            </div>
        `;
    }).join("");
}

function formatHeadlineMetric(value) {
    if (value === null || value === undefined) return "--";
    const str = String(value);
    const match = str.match(/^\$(-?)(\d+\.\d)$/);
    if (match) {
        return `${match[1] ? "-" : ""}$${match[2]}0`;
    }
    if (str.startsWith("$-")) {
        return "-" + "$" + str.slice(2);
    }
    return str;
}

function formatCurrency(num) {
    const val = Number(num || 0);
    const prefix = val < 0 ? "-$" : "$";
    return prefix + Math.abs(val).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function formatPct(ratio) {
    if (ratio === null || ratio === undefined) return "N/A";
    return `${(Number(ratio) * 100).toFixed(1)}%`;
}

function getAgentSubmetrics(agentName, metrics) {
    const m = metrics || {};
    switch (agentName) {
        case "AgentOrchestrator": {
            // #646: never show a bare "Enabled" for a dormant stub — surface
            // the resolved policy and why (Parity (stub|stale|...)).
            const mlStatus = m.ml_exit_model_status;
            let mlValue;
            if (mlStatus === "approved") {
                mlValue = m.ml_exit_arbitration_resolved_policy || "ml_weighted";
            } else if (mlStatus) {
                mlValue = `Parity (${mlStatus})`;
            } else {
                mlValue = m.ml_exit_arbitration_enabled ? "Enabled" : "Static";
            }
            // #544: never show a bare simulation "Enabled" either — surface
            // the resolved mode. Shadow = recording only (decisions
            // unchanged); Gate = TOTAL_RETURN deferrals live.
            const mcValue = !m.mc_enabled
                ? "Off"
                : (m.mc_gate_active ? "Gate (TOTAL_RETURN)" : "Shadow (recording)");
            return [
                { label: "ML Arbitration", value: mlValue },
                { label: "ML Invocations", value: String(m.ml_arbitration_invocations ?? 0) },
                { label: "MC Simulation", value: mcValue },
                { label: "MC Evaluations", value: String(m.mc_evaluations ?? 0) },
                { label: "MC Gate Defers", value: String(m.mc_gate_defers ?? 0) },
                { label: "Max P(Assignment)", value: formatPct(m.mc_last_p_assignment) },
                { label: "Max P(Stop Hit)", value: formatPct(m.mc_last_p_stop_hit) }
            ];
        }
        case "MLExitArbitrator": {
            // #646 dedicated card: dormant stub reads PAUSED/stub, never a
            // bare "Enabled" with zero invocations.
            const trainedAt = m.ml_exit_model_trained_at;
            const trainedLabel = trainedAt
                ? new Date(trainedAt * 1000).toISOString().slice(0, 10)
                : "—";
            return [
                { label: "Resolved Policy", value: String(m.ml_exit_arbitration_resolved_policy || "parity") },
                { label: "Invocations", value: String(m.ml_arbitration_invocations ?? 0) },
                { label: "Critical Bypasses", value: String(m.ml_critical_bypass_count ?? 0) },
                { label: "Model Samples", value: String(m.ml_exit_model_sample_count ?? 0) },
                { label: "Profit Heads", value: String(m.ml_exit_model_profit_head_count ?? 0) },
                { label: "Validation", value: m.ml_exit_model_validation_approved ? "Approved" : "Not approved" },
                { label: "Trained", value: trainedLabel }
            ];
        }
        case "AdaptiveEntryAgent":
            return [
                { label: "Signals Eval", value: String(m.total_signals_evaluated ?? 0) },
                { label: "Admitted Win", value: formatPct(m.admitted_win_rate) }
            ];
        case "AdaptivePnLAgent":
            return [
                { label: "Giveback Saved", value: formatCurrency(m.giveback_saved_total) },
                { label: "BE Locks", value: String(m.breakeven_locks_count ?? 0) }
            ];
        case "AdaptiveCoveredCallAgent":
            return [
                { label: "Opp. Cost Δ", value: formatCurrency(m.opportunity_cost_delta) },
                { label: "Assign. Avoid", value: formatPct(m.assignment_avoidance_rate) }
            ];
        case "AdaptiveFeedbackEngine":
            return [
                { label: "Helped / Hurt", value: `${m.helped_actions_count ?? 0} / ${m.hurt_actions_count ?? 0}` },
                { label: "CB Trips", value: String(m.circuit_breaker_trips ?? 0) }
            ];
        case "LearningEngine":
            return [
                { label: "Candidates", value: String(m.candidates_generated ?? 0) },
                { label: "Accepted", value: String(m.candidates_accepted ?? 0) }
            ];
        case "TradeLogAuditor":
            return [
                { label: "Total Findings", value: String(m.total_findings ?? 0) },
                { label: "Critical / High", value: String(m.critical_findings ?? 0) }
            ];
        default:
            return [];
    }
}

function renderAgentGrid(agentScores) {
    const grid = document.getElementById("agentFleetGrid");
    if (!grid) return;

    const entries = Object.entries(agentScores || {});
    grid.classList.toggle("fleet-count-7", entries.length === 7);

    if (entries.length === 0) {
        grid.innerHTML = `<div class="agent-fleet-empty">No agent telemetry available.</div>`;
        return;
    }

    grid.innerHTML = entries.map(([agentName, data]) => {
        const icon = AGENT_ICONS[agentName] || "🤖";
        const statusText = data.status || "HEALTHY";
        const statusClass = statusText.toLowerCase();
        const isSelected = currentAgent === agentName;
        const submetrics = getAgentSubmetrics(agentName, data.metrics);
        const subHtml = submetrics.length > 0 ? `
            <div class="agent-submetrics">
                ${submetrics.map(item => `
                    <div class="agent-submetric">
                        <span class="agent-submetric-label">${escapeHtml(item.label)}</span>
                        <span class="agent-submetric-val">${escapeHtml(item.value)}</span>
                    </div>
                `).join("")}
            </div>
        ` : "";

        return `
            <div class="agent-mini-card${isSelected ? " is-selected" : ""}"
                 role="button"
                 tabindex="0"
                 aria-pressed="${isSelected ? "true" : "false"}"
                 data-agent="${escapeHtml(agentName)}"
                 title="Click to focus ${escapeHtml(agentName)} effectiveness history">
                <div class="agent-card-top">
                    <div class="agent-card-header">
                        <span class="agent-title">
                            <span class="agent-icon" aria-hidden="true">${icon}</span>
                            <span class="agent-name-text">${escapeHtml(agentName)}</span>
                        </span>
                        <span class="status-pill ${escapeHtml(statusClass)}">${escapeHtml(statusText)}</span>
                    </div>
                    <div class="agent-metric-lbl">${escapeHtml(data.headline_metric_name)}</div>
                    <div class="agent-metric-val">${escapeHtml(formatHeadlineMetric(data.headline_metric_value))}</div>
                    <div class="agent-desc">${escapeHtml(data.summary || "")}</div>
                </div>
                ${subHtml}
            </div>
        `;
    }).join("");

    grid.querySelectorAll(".agent-mini-card").forEach(card => {
        const agentName = card.getAttribute("data-agent");
        card.addEventListener("click", () => selectAgentFocus(agentName));
        card.addEventListener("keydown", (e) => {
            if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                selectAgentFocus(agentName);
            }
        });
    });
}

function selectAgentFocus(agentName) {
    if (!agentName || agentName === "all") {
        currentAgent = "all";
    } else {
        currentAgent = currentAgent === agentName ? "all" : agentName;
    }
    updateFocusControls();
    renderAgentGrid(lastAgentScores);
    loadEfficiencyData();
}

function toggleEmptyState(id, isEmpty) {
    const el = document.getElementById(id);
    if (el) {
        el.style.display = isEmpty ? "flex" : "none";
    }
}

function renderEffectivenessChart(series) {
    const ctx = document.getElementById("effectivenessChart");
    if (!ctx) return;

    const hasData = Array.isArray(series) && series.length > 0;
    toggleEmptyState("effectivenessEmptyState", !hasData);

    const labels = (series || []).map(s => s.date);
    const dataPoints = (series || []).map(s => s.rolling_score);

    if (effectivenessChartInstance) {
        effectivenessChartInstance.destroy();
    }

    effectivenessChartInstance = new Chart(ctx, {
        type: "line",
        data: {
            labels: labels,
            datasets: [
                {
                    label: "Rolling Effectiveness (S)",
                    data: dataPoints,
                    borderColor: "#38bdf8",
                    backgroundColor: "rgba(56, 189, 248, 0.1)",
                    borderWidth: 2,
                    tension: 0.25,
                    fill: true,
                    pointBackgroundColor: dataPoints.map(v => v >= 0.2 ? "#4ade80" : v <= -0.2 ? "#f87171" : "#38bdf8")
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            scales: {
                y: {
                    min: -1.0,
                    max: 1.0,
                    grid: { color: "rgba(255, 255, 255, 0.08)" },
                    ticks: { color: "#94a3b8" }
                },
                x: {
                    grid: { color: "rgba(255, 255, 255, 0.05)" },
                    ticks: { color: "#94a3b8" }
                }
            },
            plugins: {
                legend: { labels: { color: "#cbd5e1" } }
            }
        }
    });
}

function renderBotParameters(parameterStates) {
    const ctx = document.getElementById("parameterDriftChart");
    if (!ctx) return;

    const labels = Object.keys(parameterStates || {});
    toggleEmptyState("driftEmptyState", labels.length === 0);

    const driftPcts = labels.map(k => {
        const val = Number((parameterStates[k] || {}).drift_pct ?? 0);
        return Number.isFinite(val) ? val : 0;
    });
    const bgColors = driftPcts.map(d => Math.abs(d) > 25 ? "rgba(239, 68, 68, 0.7)" : "rgba(99, 102, 241, 0.7)");

    if (parameterDriftChartInstance) {
        parameterDriftChartInstance.destroy();
    }

    parameterDriftChartInstance = new Chart(ctx, {
        type: "bar",
        data: {
            labels: labels.map(l => l.replace(/_/g, " ")),
            datasets: [
                {
                    label: "Drift vs Baseline (%)",
                    data: driftPcts,
                    backgroundColor: bgColors,
                    borderRadius: 4
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            scales: {
                y: {
                    suggestedMin: -40,
                    suggestedMax: 40,
                    grid: { color: "rgba(255, 255, 255, 0.08)" },
                    ticks: {
                        color: "#94a3b8",
                        callback: v => v + "%"
                    }
                },
                x: {
                    grid: { display: false },
                    ticks: { color: "#94a3b8", font: { size: 10 } }
                }
            },
            plugins: {
                legend: { labels: { color: "#cbd5e1" } }
            }
        }
    });
}

function renderLatencyChart(slaMetrics) {
    const ctx = document.getElementById("latencyChart");
    if (!ctx) return;

    const phases = ["Adaptive PnL Phase", "Marks & Distances", "Order Dispatch"];
    const p50s = [
        (slaMetrics.cascade_phase_adaptive || {}).p50_ms || 0,
        (slaMetrics.cascade_phase_marks || {}).p50_ms || 0,
        (slaMetrics.cascade_phase_orders || {}).p50_ms || 0,
    ];
    const p95s = [
        (slaMetrics.cascade_phase_adaptive || {}).p95_ms || 0,
        (slaMetrics.cascade_phase_marks || {}).p95_ms || 0,
        (slaMetrics.cascade_phase_orders || {}).p95_ms || 0,
    ];
    const p99s = [
        (slaMetrics.cascade_phase_adaptive || {}).p99_ms || 0,
        (slaMetrics.cascade_phase_marks || {}).p99_ms || 0,
        (slaMetrics.cascade_phase_orders || {}).p99_ms || 0,
    ];

    const totalSamples = [
        (slaMetrics.cascade_phase_adaptive || {}).count || 0,
        (slaMetrics.cascade_phase_marks || {}).count || 0,
        (slaMetrics.cascade_phase_orders || {}).count || 0,
    ].reduce((sum, n) => sum + n, 0);
    const hasNonZeroLatency = [...p50s, ...p95s, ...p99s].some(v => v > 0);
    toggleEmptyState("latencyEmptyState", totalSamples === 0 && !hasNonZeroLatency);

    if (latencyChartInstance) {
        latencyChartInstance.destroy();
    }

    latencyChartInstance = new Chart(ctx, {
        type: "bar",
        data: {
            labels: phases,
            datasets: [
                { label: "p50 (ms)", data: p50s, backgroundColor: "rgba(56, 189, 248, 0.6)" },
                { label: "p95 (ms)", data: p95s, backgroundColor: "rgba(234, 179, 8, 0.6)" },
                { label: "p99 (ms)", data: p99s, backgroundColor: "rgba(239, 68, 68, 0.6)" }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            scales: {
                y: {
                    beginAtZero: true,
                    grid: { color: "rgba(255, 255, 255, 0.08)" },
                    ticks: { color: "#94a3b8", callback: v => v + " ms" }
                },
                x: {
                    grid: { display: false },
                    ticks: { color: "#cbd5e1" }
                }
            },
            plugins: {
                legend: { labels: { color: "#cbd5e1" } }
            }
        }
    });
}

function renderAuditTable(actions) {
    const tbody = document.getElementById("auditTableBody");
    if (!tbody) return;

    if (!actions || actions.length === 0) {
        tbody.innerHTML = `<tr><td colspan="7" style="text-align: center; color: #64748b; padding: 24px;">No recent actions recorded.</td></tr>`;
        return;
    }

    tbody.innerHTML = actions.slice(0, 50).map(a => {
        const outcome = a.outcome || {};
        const rawPnl = a.final_pnl ?? outcome.final_pnl;
        const pnlNum = rawPnl !== undefined && rawPnl !== null ? Number(rawPnl) : NaN;
        const hasPnl = Number.isFinite(pnlNum);
        const pnlStr = hasPnl ? (pnlNum >= 0 ? `+$${pnlNum.toFixed(2)}` : `-$${Math.abs(pnlNum).toFixed(2)}`) : "--";
        const pnlClass = hasPnl ? (pnlNum > 0 ? "val-positive" : pnlNum < 0 ? "val-negative" : "") : "";

        const rawR = a.realized_r ?? outcome.realized_r;
        const rNum = rawR !== undefined && rawR !== null ? Number(rawR) : NaN;
        const rStr = Number.isFinite(rNum) ? `${rNum.toFixed(2)}R` : "--";
        const isResolved = Boolean(a.resolved || outcome.resolved);
        const tsRaw = String(a.created_at || a.timestamp || "");
        const tsFormatted = tsRaw ? tsRaw.substring(0, 19).replace("T", " ") : "--";
        const thresholdStr = a.threshold_used ?? "--";

        return `
            <tr>
                <td style="font-family:'JetBrains Mono',monospace;">${escapeHtml(tsFormatted)}</td>
                <td><strong>${escapeHtml(a.symbol || "--")}</strong></td>
                <td><code>${escapeHtml(a.action_type || "--")}</code></td>
                <td>${escapeHtml(thresholdStr)}</td>
                <td class="${pnlClass}">${escapeHtml(pnlStr)}</td>
                <td>${escapeHtml(rStr)}</td>
                <td>
                    <span class="status-pill ${isResolved ? "healthy" : "paused"}">
                        ${isResolved ? "RESOLVED" : "IN-FLIGHT"}
                    </span>
                </td>
            </tr>
        `;
    }).join("");
}

function onSymbolFilterChange() {
    const select = document.getElementById("symbolFilter");
    if (select) {
        currentSymbol = select.value;
        loadEfficiencyData();
    }
}

function onAgentFilterChange() {
    const select = document.getElementById("agentFilter");
    if (select) {
        currentAgent = select.value;
        updateFocusControls();
        renderAgentGrid(lastAgentScores);
        loadEfficiencyData();
    }
}

function onWindowFilterChange() {
    const select = document.getElementById("windowFilter");
    if (select) {
        currentWindow = parseInt(select.value, 10);
        loadEfficiencyData();
    }
}
