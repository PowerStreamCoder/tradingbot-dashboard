/**
 * Learning & Analysis Dashboard JavaScript
 * Handles loading, filtering, and decision-making for bot learning insights
 */

let allFindings = [];

function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
}

/**
 * Extract validated potential savings for the tile.
 *
 * Only completed authoritative simulations count: backtest_status=completed
 * + engine=quick_backtest_eval + non-advisory delta_pnl. Analyzer
 * in_sample_counterfactual_pnl formulas (50%/30%/100% of losses) and
 * advisory heuristic deltas are deliberately excluded (Phase 3 gate) —
 * they are display context on the card, not validated money.
 */
function extractPotentialSavings(finding) {
    const bt = finding && finding.backtest_results;
    if (!bt || typeof bt !== 'object') return 0;
    if (finding.backtest_status !== 'completed') return 0;
    if (bt.engine !== 'quick_backtest_eval' || bt.advisory === true) return 0;
    const v = (bt.deltas && typeof bt.deltas.delta_pnl === 'number') ? bt.deltas.delta_pnl : 0;
    return v > 0 ? v : 0;
}

const TIER_META = {
    clamped_micro: { label: '🟢 Clamped Micro', cls: 'tier-micro', title: 'Conservative (≤5%) learning-owned change within hard clamps — express review.' },
    standard:      { label: '🟠 Standard Review', cls: 'tier-standard', title: 'Standard governance review required.' },
    observation:   { label: '👁 Observation', cls: 'tier-observation', title: 'Informational — no config change to apply.' },
};

const BACKTEST_META = {
    queued:    { label: '⏳ Backtest queued', cls: 'bt-queued' },
    running:   { label: '⚙️ Backtest running', cls: 'bt-running' },
    completed: { label: '✅ Backtested', cls: 'bt-completed' },
    failed:    { label: '⚠️ Backtest failed', cls: 'bt-failed' },
    not_applicable: { label: '', cls: '' },
};

/**
 * Render the #269 review-tier badge, backtest status, ΔSharpe/ΔPnL deltas, and
 * the natural-language macro brief for a finding.
 */
function renderTierAndBacktest(finding) {
    const tier = TIER_META[finding.review_tier] || null;
    const bt = finding.backtest_results || {};
    const btStatus = finding.backtest_status || 'not_applicable';
    const btMeta = BACKTEST_META[btStatus] || null;

    let badges = '';
    if (tier) {
        badges += `<span class="tier-pill ${tier.cls}" title="${escapeHtml(tier.title)}">${escapeHtml(tier.label)}</span>`;
    }
    if (btMeta && btMeta.label) {
        badges += `<span class="bt-pill ${btMeta.cls}">${escapeHtml(btMeta.label)}</span>`;
    }

    // Backtest delta grid (only when a completed backtest carries deltas).
    let deltaHtml = '';
    if (btStatus === 'completed' && bt.deltas && typeof bt.deltas === 'object') {
        const d = bt.deltas;
        const advisory = bt.advisory === true;
        const fmt = (v, suffix = '', dp = 2) => {
            if (typeof v !== 'number') return '—';
            const sign = v > 0 ? '+' : '';
            return `${sign}${v.toFixed(dp)}${suffix}`;
        };
        const cell = (label, v, suffix, goodWhenPositive) => {
            let cls = 'delta-neutral';
            if (typeof v === 'number' && v !== 0) {
                const good = goodWhenPositive ? v > 0 : v < 0;
                cls = good ? 'delta-good' : 'delta-bad';
            }
            return `<div class="bt-delta ${cls}"><span class="bt-delta-label">${label}</span><span class="bt-delta-val">${fmt(v, suffix)}</span></div>`;
        };
        deltaHtml = `
            <div class="backtest-deltas">
                <div class="bt-deltas-head">
                    ${advisory ? '<span class="bt-advisory" title="Heuristic estimate — not a full backtest; not used for tier gating.">Heuristic estimate (advisory)</span>' : '<span class="bt-authoritative">Backtest (90d)</span>'}
                    <span class="bt-engine">engine: <code>${escapeHtml(String(bt.engine || 'unknown'))}</code></span>
                </div>
                <div class="bt-delta-grid">
                    ${cell('Δ Sharpe', d.delta_sharpe, '', true)}
                    ${cell('Δ Win Rate', d.delta_win_rate_pct, '%', true)}
                    ${cell('Δ Max DD', d.delta_max_drawdown_pct, '%', false)}
                    ${cell('Δ P&amp;L', d.delta_pnl, '', true)}
                </div>
            </div>
        `;
    }

    // Natural-language macro brief (#269 Pillar 4). Rows persisted before
    // GEMINI_API_KEY was provisioned on the VM carry the old deterministic
    // template (it always starts "Macro Diagnostic Brief:") — that is a
    // placeholder, not a synthesis, so suppress it like a missing brief.
    let macroHtml = '';
    const macroContext = (finding.macro_context || '').trim();
    if (macroContext && !macroContext.startsWith('Macro Diagnostic Brief:')) {
        macroHtml = `
            <div class="macro-brief">
                <span class="macro-icon">🧠</span>
                <div class="macro-body"><strong>Macro brief:</strong> ${escapeHtml(macroContext)}</div>
            </div>
        `;
    }

    if (!badges && !deltaHtml && !macroHtml) return { badges: '', body: '' };
    return { badges, body: deltaHtml + macroHtml };
}

function formatFindingTitle(title) {
    if (!title) return 'Learning Insight';
    let t = String(title).trim();
    // Check if title ends with truncated "on" or "on <all symbols>"
    if (t.toLowerCase().endsWith(' on') || t.toLowerCase().endsWith(' on <all symbols>') || t.toLowerCase().endsWith(' on all symbols')) {
        t = t.replace(/\s+on(\s*(<all symbols>|all symbols))?$/i, '');
        return `${escapeHtml(t)} on <span class="scope-pill">🌐 All Symbols (Global)</span>`;
    }
    // Replace <all symbols> or All Symbols in title
    if (t.includes('<all symbols>')) {
        return escapeHtml(t).replace(/&lt;all symbols&gt;/gi, '<span class="scope-pill">🌐 All Symbols (Global)</span>');
    }
    return escapeHtml(t);
}

/**
 * Show toast notification
 * @param {string} message - Message to display
 * @param {string} type - Type of toast ('success' or 'error')
 */
function showToast(message, type = 'success') {
    const toast = document.getElementById('toast');
    toast.textContent = message;
    toast.className = `toast ${type} show`;
    setTimeout(() => toast.classList.remove('show'), 3000);
}

/**
 * Load learning findings from API
 */
async function loadFindings() {
    const container = document.getElementById('findings-container');
    if (container) {
        container.innerHTML = '<div class="loading">Loading findings...</div>';
    }

    try {
        const statusFilter = document.getElementById('filter-status')?.value || 'pending_review';
        const response = await fetch(`/api/learning-candidates?status=${encodeURIComponent(statusFilter)}&_t=${Date.now()}`, {
            credentials: 'include',
            cache: 'no-store'
        });

        if (response.status === 401) {
            if (container) {
                container.innerHTML = `
                    <div class="empty-state">
                        <h2>⚠️ Authentication Required</h2>
                        <p>Your session has expired. Please <a href="/learning-review" style="color: #38bdf8; text-decoration: underline;">log in</a> to view learning findings.</p>
                    </div>
                `;
            }
            return;
        }

        if (!response.ok) {
            let errorMsg = `HTTP ${response.status}: ${response.statusText}`;
            try {
                const errData = await response.json();
                errorMsg = errData.detail || errorMsg;
            } catch (_) {}
            throw new Error(errorMsg);
        }

        const data = await response.json();
        allFindings = data.findings || [];

        updateStats(allFindings);
        renderFindings(allFindings);
    } catch (error) {
        console.error('Failed to load findings:', error);
        if (container) {
            container.innerHTML = `
                <div class="empty-state">
                    <h2>Error loading findings</h2>
                    <p>${error.message}</p>
                </div>
            `;
        }
    }
}

/**
 * Update statistics cards
 * @param {Array} findings - Array of finding objects
 */
function updateStats(findings) {
    const pendingList = findings.filter(f => f.status === 'pending_review');
    const pending = pendingList.length;
    const critical = pendingList.filter(f => f.priority === 'critical').length;
    const high = pendingList.filter(f => f.priority === 'high').length;
    const med = pendingList.filter(f => f.priority === 'medium').length;
    const low = pendingList.filter(f => f.priority === 'low').length;
    const opportunity = pendingList.filter(f => f.priority === 'opportunity').length;

    let potentialSavings = 0;
    // Match the /stats endpoint: retained (archived/expired/decided) rows are
    // excluded from potential savings so browsing history cannot inflate it.
    pendingList.forEach(f => {
        potentialSavings += extractPotentialSavings(f);
    });

    document.getElementById('stat-pending').textContent = pending;
    document.getElementById('stat-high').textContent = high;
    document.getElementById('stat-savings').textContent = `$${potentialSavings.toFixed(0)}`;

    const bAll = document.getElementById('badge-learning-all');
    if (bAll) bAll.textContent = pending;
    const bCritical = document.getElementById('badge-learning-critical');
    if (bCritical) bCritical.textContent = critical;
    const bHigh = document.getElementById('badge-learning-high');
    if (bHigh) bHigh.textContent = high;
    const bMed = document.getElementById('badge-learning-medium');
    if (bMed) bMed.textContent = med;
    const bLow = document.getElementById('badge-learning-low');
    if (bLow) bLow.textContent = low;
    const bOpportunity = document.getElementById('badge-learning-opportunity');
    if (bOpportunity) bOpportunity.textContent = opportunity;

    // Find most recent finding safely handling null/missing timestamps
    const validDates = findings
        .map(f => (f.created_at ? new Date(f.created_at) : null))
        .filter(d => d && !isNaN(d.getTime()));

    if (validDates.length > 0) {
        const latestTime = Math.max(...validDates.map(d => d.getTime()));
        const latestDate = new Date(latestTime);
        document.getElementById('stat-last-run').textContent = latestDate.toLocaleDateString();
    } else {
        document.getElementById('stat-last-run').textContent = 'Never';
    }
}

function selectLearningPriorityTab(btn, priority) {
    document.querySelectorAll('#learning-priority-tabs .dash-tab-btn').forEach(b => b.classList.remove('active'));
    if (btn) btn.classList.add('active');
    const select = document.getElementById('filter-priority');
    if (select) select.value = priority;
    renderFindings(allFindings);
}
window.selectLearningPriorityTab = selectLearningPriorityTab;

function handleLearningSearch(val) {
    const clearBtn = document.getElementById('learning-search-clear-btn');
    if (clearBtn) clearBtn.style.display = val ? 'flex' : 'none';
    renderFindings(allFindings);
}
window.handleLearningSearch = handleLearningSearch;

function clearLearningSearch() {
    const input = document.getElementById('learning-search');
    if (input) input.value = '';
    const clearBtn = document.getElementById('learning-search-clear-btn');
    if (clearBtn) clearBtn.style.display = 'none';
    renderFindings(allFindings);
}
window.clearLearningSearch = clearLearningSearch;

function filterFindings() {
    renderFindings(allFindings);
}
window.filterFindings = filterFindings;

/**
 * Render filtered findings
 * @param {Array} findings - Array of finding objects
 */
function renderFindings(findings) {
    const container = document.getElementById('findings-container');

    // Apply filters
    const priorityFilter = document.getElementById('filter-priority').value;
    const typeFilter = document.getElementById('filter-type').value;
    const searchQuery = (document.getElementById('learning-search')?.value || '').toLowerCase().trim();

    // The API applies the status filter; archived/expired records are retained in
    // Firestore and only shown when explicitly requested from the status dropdown.
    let filtered = findings.slice();

    if (priorityFilter !== 'all') {
        filtered = filtered.filter(f => f.priority === priorityFilter);
    }

    if (typeFilter !== 'all') {
        filtered = filtered.filter(f => f.type === typeFilter);
    }

    if (searchQuery) {
        filtered = filtered.filter(f => {
            const title = String(f.title || '').toLowerCase();
            const id = String(f.finding_id || '').toLowerCase();
            const desc = String(f.description || '').toLowerCase();
            const type = String(f.type || '').toLowerCase();
            const rule = String(f.proposed_rule?.name || f.proposed_rule?.rule || '').toLowerCase();
            return title.includes(searchQuery) || id.includes(searchQuery) || desc.includes(searchQuery) || type.includes(searchQuery) || rule.includes(searchQuery);
        });
    }

    if (filtered.length === 0) {
        container.innerHTML = `
            <div class="dash-empty-state">
                <div class="dash-empty-icon">🎉</div>
                <div class="dash-empty-title">All clear!</div>
                <div class="dash-empty-desc">No matching pending learning candidates found.</div>
            </div>
        `;
        return;
    }

    // Sort by severity score (desc), then priority label. The map must cover
    // every writer priority: a missing key made the comparator return NaN
    // for critical/opportunity rows (order unspecified).
    const priorityOrder = { critical: 0, high: 1, medium: 2, low: 3, opportunity: 4 };
    const scoreOf = (f) => { const s = parseFloat(f.priority_score); return Number.isFinite(s) ? s : 0; };
    filtered.sort((a, b) =>
        (scoreOf(b) - scoreOf(a)) ||
        ((priorityOrder[a.priority] ?? 3) - (priorityOrder[b.priority] ?? 3)) ||
        String(a.created_at || '').localeCompare(String(b.created_at || '')));

    container.innerHTML = filtered.map(finding => {
        const tierBt = renderTierAndBacktest(finding);
        // Point-of-action honesty: an advisory/no-change card records the
        // decision only; only a card with learning-owned config changes
        // queues anything for the bot to apply.
        const applyState = deriveLearningApplyState(finding.proposed_rule, finding.config_changes, finding);
        const approveLabel = applyState.isAdvisory
            ? '✓ Acknowledge (record only — applies nothing)'
            : '✓ Approve — queue config change';
        return `
        <div class="finding-card">
            <div class="finding-header">
                <div class="finding-title">
                    <h2>${formatFindingTitle(finding.title)}</h2>
                    <div class="finding-id">${escapeHtml(finding.finding_id)}</div>
                </div>
                <div class="badges">
                    <span class="dash-status-pill ${escapeHtml(finding.priority || 'low')}">
                        <span class="status-pulse ${(finding.priority === 'critical' || finding.priority === 'high') ? 'red' : (finding.priority === 'medium' ? 'amber' : 'green')}"></span>
                        ${escapeHtml((finding.priority || 'low').toUpperCase())}
                    </span>
                    <span class="dash-status-pill neutral">${escapeHtml(String(finding.type || '').replace(/_/g, ' ').toUpperCase())}</span>
                    ${finding.status && finding.status !== 'pending_review' ? `<span class="dash-status-pill neutral">${escapeHtml(String(finding.status).toUpperCase())}</span>` : ''}
                    ${tierBt.badges}
                </div>
            </div>

            <div class="finding-description">
                ${escapeHtml(finding.description)}
            </div>

            ${tierBt.body}

            <div class="evidence-section">
                <h3>📊 Telemetry &amp; Backtest Evidence</h3>
                <div class="evidence-grid">
                    ${renderEvidenceItems(finding.evidence)}
                </div>
            </div>

            ${renderProposedRule(finding.proposed_rule, finding.config_changes, finding)}

            <div class="user-notes">
                <label for="notes-${escapeHtml(finding.finding_id)}">Your Notes / Modifications:</label>
                <textarea
                    id="notes-${escapeHtml(finding.finding_id)}"
                    placeholder="Add context, suggest modifications, or explain your decision..."
                ></textarea>
            </div>

            <div class="actions" style="display: flex; gap: 10px; margin-top: 15px; flex-wrap: wrap;">
                <button class="dash-btn dash-btn-success" title="${applyState.isAdvisory ? 'Records your decision only — this card has no learning-owned change to apply' : 'Queues this card\u2019s learning-owned config changes for the bot governance refresh'}" onclick="handleDecision('${escapeHtml(finding.finding_id)}', 'approved')">
                    ${escapeHtml(approveLabel)}
                </button>
                <button class="dash-btn dash-btn-secondary" onclick="handleDecision('${escapeHtml(finding.finding_id)}', 'modified')">
                    ✎ Request Modification
                </button>
                <button class="dash-btn dash-btn-danger" onclick="handleDecision('${escapeHtml(finding.finding_id)}', 'rejected')">
                    ✕ Reject
                </button>
                ${renderDecisionOptions(finding)}
                ${finding.status && finding.status !== 'pending_review' ? `
                <button class="dash-btn dash-btn-secondary" onclick="handleDecision('${escapeHtml(finding.finding_id)}', 'pending_review')">
                    ↩ Restore to Queue
                </button>` : `
                <button class="dash-btn dash-btn-secondary" onclick="handleDecision('${escapeHtml(finding.finding_id)}', 'archived')" title="Retain the record but remove it from the active queue">
                    🗄 Archive
                </button>
                <button class="dash-btn dash-btn-secondary" onclick="handleDecision('${escapeHtml(finding.finding_id)}', 'expired')" title="Retain the record and mark it no longer actionable">
                    ⏳ Expire
                </button>`}
            </div>
        </div>
    `;
    }).join('');
}

const BRANCH_LABELS = {
    'overnight_gap': 'Overnight Gap Protection',
    'emergency': 'Emergency Circuit Breaker',
    'stop_loss': 'Hard Stop Loss',
    'atr_stop': 'Dynamic ATR Stop',
    'trailing_stop': 'Profit Trailing Stop',
    'regime_flip': 'Macro Regime Shift',
    'sma_slope': 'SMA Slope Reversal',
    'profit_target': 'Take Profit Target',
    'max_hold': 'Max Holding Duration',
    'hold': 'Position Holding State'
};

/**
 * Derive the field-ownership view of a candidate.
 *
 * Strict routing: only learning-owned fields are auto-applyable; anything the
 * learning authority does not own is an escalation advisory. Understands BOTH
 * the new payload shape (proposed_rule.apply_eligible / .escalations) and the
 * legacy shape (top-level owner/escalation with decoder fields still sitting in
 * config_changes) so already-queued candidates render correctly too.
 */
function deriveLearningApplyState(rule, configChanges, finding) {
    rule = rule || {};
    configChanges = configChanges || {};
    const configKeys = Object.keys(configChanges);

    let escalations = Array.isArray(rule.escalations) ? rule.escalations.slice()
        : (Array.isArray(finding && finding.escalations) ? finding.escalations.slice() : []);
    if (!escalations.length && Array.isArray(finding && finding.escalation)) {
        // Legacy persisted shape. Older docs stored [owner, field] pairs; since
        // #295 they are stored as { owner, field } objects (Firestore rejects
        // the tuple form as a nested array). Accept both.
        escalations = finding.escalation
            .filter(e => (Array.isArray(e) && e.length === 2) || (e && typeof e === 'object' && !Array.isArray(e)))
            .map(e => Array.isArray(e) ? { owner: e[0], field: e[1] } : { owner: e.owner || '', field: e.field || '' });
    }
    const topOwner = finding && finding.owner;
    if (!escalations.length && topOwner && topOwner !== 'learning' && configKeys.length) {
        escalations = configKeys.map(field => ({ owner: topOwner, field }));
    }

    const escFields = new Set(escalations.map(e => e.field).filter(Boolean));
    const learningKeys = configKeys.filter(k => !escFields.has(k));
    const applyEligible = rule.apply_eligible === true
        || (rule.apply_eligible === undefined && learningKeys.length > 0 && escalations.length === 0);
    return { configKeys, escalations, escFields, learningKeys, applyEligible, isAdvisory: !applyEligible };
}

/**
 * Render structured proposed rule section
 */
function renderProposedRule(rule, configChanges, finding) {
    rule = rule || {};
    configChanges = configChanges || {};
    const state = deriveLearningApplyState(rule, configChanges, finding);
    const { configKeys, escalations, escFields, applyEligible, isAdvisory } = state;

    // 1. Suggestion or primary recommendation banner
    let suggestionHtml = '';
    const suggestionText = rule.suggestion || rule.action || (finding && finding.recommendations && finding.recommendations[0]) || '';
    if (suggestionText) {
        suggestionHtml = `
            <div class="rule-suggestion-banner">
                <span class="suggestion-icon">💡</span>
                <div class="suggestion-body">
                    <strong>Recommended Strategy Action:</strong>
                    <div class="suggestion-text">${escapeHtml(suggestionText)}</div>
                </div>
            </div>
        `;
    }

    // 1b. Escalation / advisory banner: no learning-owned change to apply.
    let escalationHtml = '';
    if (isAdvisory) {
        const owners = [...new Set(escalations.map(e => e.owner).filter(Boolean))];
        const fields = escalations.map(e => e.field).filter(Boolean);
        const reasonHtml = owners.length
            ? `Approving this records the decision and routes it to the <code>${escapeHtml(owners.join(', '))}</code> ownership surface for review; it does <em>not</em> change the live strategy config.`
            : 'This candidate has no learning-owned, apply-eligible change to apply (it may be a no-op or purely informational).';
        escalationHtml = `
            <div class="rule-escalation-banner">
                <span class="esc-icon">⚠️</span>
                <div class="esc-body">
                    <strong>Advisory — not auto-applied.</strong>
                    ${reasonHtml}
                    ${fields.length ? `<div class="esc-fields">Field(s): ${fields.map(f => `<code>${escapeHtml(f)}</code>`).join(', ')}</div>` : ''}
                </div>
            </div>
        `;
    }

    // 2. Structured Metadata Grid
    const cards = [];

    // Target Branch if present
    if (rule.branch) {
        const branchName = BRANCH_LABELS[rule.branch] || rule.branch.replace(/_/g, ' ').replace(/\b\w/g, l => l.toUpperCase());
        cards.push(`
            <div class="rule-meta-card">
                <span class="meta-label">Target Exit Branch</span>
                <span class="meta-val"><strong>${escapeHtml(branchName)}</strong> (<code>${escapeHtml(rule.branch)}</code>)</span>
            </div>
        `);
    }

    // Kind / Reachability Issue if present
    if (rule.kind) {
        let kindLabel = '';
        let chipClass = '';
        if (rule.kind === 'dead') {
            kindLabel = '🟣 Dead (Evaluated but Unfired)';
            chipClass = 'chip-dead';
        } else if (rule.kind === 'contended') {
            kindLabel = '⚡ Contended (Satisfied but Preempted)';
            chipClass = 'chip-contended';
        } else {
            kindLabel = '🟡 Shadowed (Never Reached by Cascade)';
            chipClass = 'chip-shadowed';
        }
        cards.push(`
            <div class="rule-meta-card">
                <span class="meta-label">Diagnostic Status</span>
                <span class="meta-val"><span class="chip ${chipClass}">${kindLabel}</span></span>
            </div>
        `);
    }

    // Type if valid (not undefined or empty)
    if (rule.type && rule.type !== 'undefined') {
        cards.push(`
            <div class="rule-meta-card">
                <span class="meta-label">Rule Type</span>
                <span class="meta-val"><code>${escapeHtml(String(rule.type).replace(/_/g, ' '))}</code></span>
            </div>
        `);
    }

    // Action if valid (not undefined, empty, or duplicate of suggestion)
    if (rule.action && rule.action !== 'undefined' && rule.action !== suggestionText) {
        cards.push(`
            <div class="rule-meta-card">
                <span class="meta-label">Proposed Action</span>
                <span class="meta-val"><code>${escapeHtml(String(rule.action).replace(/_/g, ' '))}</code></span>
            </div>
        `);
    }

    // Config Field / Parameter
    const targetField = rule.owner_field || rule.param || (configKeys.length ? configKeys[0] : null);
    if (targetField) {
        cards.push(`
            <div class="rule-meta-card">
                <span class="meta-label">Configuration Field</span>
                <span class="meta-val"><code>${escapeHtml(targetField)}</code></span>
            </div>
        `);
    }

    // Proposed Value
    const propVal = rule.proposed_value !== undefined ? rule.proposed_value : (targetField ? configChanges[targetField] : undefined);
    if (propVal !== undefined && propVal !== null && propVal !== '') {
        cards.push(`
            <div class="rule-meta-card">
                <span class="meta-label">Proposed Value</span>
                <span class="meta-val val-proposed">${escapeHtml(String(propVal))}</span>
            </div>
        `);
    } else if (rule.kind === 'contended') {
        cards.push(`
            <div class="rule-meta-card">
                <span class="meta-label">Implementation</span>
                <span class="meta-val val-contended">Arbitration / Priority Tuning</span>
            </div>
        `);
    } else if (rule.kind === 'shadowed' || !propVal) {
        cards.push(`
            <div class="rule-meta-card">
                <span class="meta-label">Implementation</span>
                <span class="meta-val val-structural">Structural / Cascade Reordering</span>
            </div>
        `);
    }

    // Parameter Diff list (learning-owned changes only; escalated fields are
    // surfaced by the advisory banner instead of being shown as "to apply").
    const learningKeys = configKeys.filter(k => !escFields.has(k));
    let configChangesHtml = '';
    if (learningKeys.length) {
        const changeRows = learningKeys.map(k => `
            <div class="config-diff-item">
                <code>${escapeHtml(k)}</code> ➔ <strong class="new-val">${escapeHtml(String(configChanges[k]))}</strong>
            </div>
        `).join('');
        configChangesHtml = `
            <div class="config-changes-preview">
                <span class="diff-title">Learning-owned configuration changes to apply on approval:</span>
                ${changeRows}
            </div>
        `;
    }

    return `
        <div class="proposed-rule">
            <h4>📝 Proposed Rule &amp; Action Plan</h4>
            ${suggestionHtml}
            ${escalationHtml}
            <div class="rule-meta-grid">
                ${cards.join('')}
            </div>
            ${configChangesHtml}
            <details class="rule-raw-details">
                <summary>View Technical Rule Payload (JSON)</summary>
                <pre>${escapeHtml(JSON.stringify(rule, null, 2))}</pre>
            </details>
        </div>
    `;
}

/**
 * Render evidence items for a finding
 * @param {Object} evidence - Evidence data object
 * @returns {string} HTML string of evidence items
 */
function renderEvidenceItems(evidence) {
    if (!evidence || typeof evidence !== 'object') {
        return '<div class="evidence-empty">No telemetry evidence attached.</div>';
    }
    const items = [];

    // Session-based telemetry evidence
    if (evidence.session_count !== undefined) {
        items.push(`
            <div class="evidence-item">
                <div class="label">Sessions Analyzed</div>
                <div class="value">${evidence.session_count}</div>
            </div>
        `);
    }

    if (evidence.shadowed_sessions !== undefined) {
        const base = evidence.active_sessions || evidence.session_count || 1;
        const pct = ((evidence.shadowed_sessions / base) * 100).toFixed(0);
        items.push(`
            <div class="evidence-item ${evidence.shadowed_sessions > 0 ? 'item-alert' : ''}">
                <div class="label">Shadowed Sessions</div>
                <div class="value">${evidence.shadowed_sessions} <span class="sub-val">(${pct}%)</span></div>
            </div>
        `);
    }

    if (evidence.contended_sessions !== undefined) {
        const base = evidence.active_sessions || evidence.session_count || 1;
        const pct = ((evidence.contended_sessions / base) * 100).toFixed(0);
        items.push(`
            <div class="evidence-item ${evidence.contended_sessions > 0 ? 'item-warning' : ''}">
                <div class="label">Contended Sessions</div>
                <div class="value">${evidence.contended_sessions} <span class="sub-val">(${pct}%)</span></div>
            </div>
        `);
    }

    if (evidence.dead_sessions !== undefined) {
        const base = evidence.active_sessions || evidence.session_count || 1;
        const pct = ((evidence.dead_sessions / base) * 100).toFixed(0);
        items.push(`
            <div class="evidence-item ${evidence.dead_sessions > 0 ? 'item-alert' : ''}">
                <div class="label">Dead / Unfired Sessions</div>
                <div class="value">${evidence.dead_sessions} <span class="sub-val">(${pct}%)</span></div>
            </div>
        `);
    }

    if (evidence.fired_sessions !== undefined) {
        items.push(`
            <div class="evidence-item ${evidence.fired_sessions > 0 ? 'item-success' : ''}">
                <div class="label">Fired Sessions</div>
                <div class="value">${evidence.fired_sessions}</div>
            </div>
        `);
    }

    if (evidence.active_sessions !== undefined && evidence.active_sessions !== evidence.session_count) {
        items.push(`
            <div class="evidence-item">
                <div class="label">Active Sessions</div>
                <div class="value">${evidence.active_sessions}</div>
            </div>
        `);
    }

    if (evidence.total_evaluated !== undefined) {
        items.push(`
            <div class="evidence-item">
                <div class="label">Branch Checks</div>
                <div class="value">${evidence.total_evaluated}</div>
            </div>
        `);
    }

    if (evidence.max_proximity !== undefined) {
        const proxPct = (Number(evidence.max_proximity) * 100).toFixed(0);
        items.push(`
            <div class="evidence-item">
                <div class="label">Peak Proximity Saturation</div>
                <div class="value">${Number(evidence.max_proximity).toFixed(2)} <span class="sub-val">(${proxPct}%)</span></div>
            </div>
        `);
    }

    // Trade-based evidence
    if (evidence.sample_size) {
        items.push(`
            <div class="evidence-item">
                <div class="label">Sample Size</div>
                <div class="value">${evidence.sample_size} trades</div>
            </div>
        `);
    }

    if (evidence.win_rate !== undefined) {
        items.push(`
            <div class="evidence-item">
                <div class="label">Win Rate</div>
                <div class="value">${(evidence.win_rate * 100).toFixed(1)}%</div>
            </div>
        `);
    }

    if (evidence.avg_pnl !== undefined) {
        const pnlFormatted = typeof formatPrice === 'function' ? formatPrice(evidence.avg_pnl) : `$${evidence.avg_pnl}`;
        items.push(`
            <div class="evidence-item">
                <div class="label">Avg P&L</div>
                <div class="value">${pnlFormatted}</div>
            </div>
        `);
    }

    if (evidence.total_pnl !== undefined) {
        const pnlFormatted = typeof formatPrice === 'function' ? formatPrice(evidence.total_pnl) : `$${evidence.total_pnl}`;
        items.push(`
            <div class="evidence-item">
                <div class="label">Total P&L</div>
                <div class="value">${pnlFormatted}</div>
            </div>
        `);
    }

    // Exit-surface advisory: fill-level outcomes are the only figures that may
    // be called realized exits. Keep the per-tick counts in a separate item.
    const realized = evidence.realized_exits;
    if (realized && typeof realized === 'object') {
        if (realized.realized_exits !== undefined) {
            items.push(`
                <div class="evidence-item">
                    <div class="label">Realized Exits (per position)</div>
                    <div class="value">${realized.realized_exits}</div>
                </div>
            `);
        }
        if (realized.win_rate !== undefined && realized.win_rate !== null) {
            items.push(`
                <div class="evidence-item">
                    <div class="label">Realized Win Rate</div>
                    <div class="value">${(Number(realized.win_rate) * 100).toFixed(0)}%</div>
                </div>
            `);
        }
        if (realized.net_pnl !== undefined) {
            const net = Number(realized.net_pnl) || 0;
            const netText = `${net < 0 ? '-' : '+'}$${Math.abs(net).toFixed(2)}`;
            items.push(`
                <div class="evidence-item ${net < 0 ? 'item-alert' : 'item-success'}">
                    <div class="label">Realized Net P&L</div>
                    <div class="value">${netText}</div>
                </div>
            `);
        }
        if (Array.isArray(realized.by_reason)) {
            for (const [reason, stats] of realized.by_reason.slice(0, 5)) {
                const rate = stats && stats.win_rate !== undefined && stats.win_rate !== null
                    ? `${(Number(stats.win_rate) * 100).toFixed(0)}%` : 'n/a';
                const reasonNet = Number((stats && stats.net_pnl) || 0) || 0;
                const reasonNetText = `${reasonNet < 0 ? '-' : '+'}$${Math.abs(reasonNet).toFixed(2)}`;
                items.push(`
                    <div class="evidence-item">
                        <div class="label">${escapeHtml(String(reason))}</div>
                        <div class="value">${Number((stats && stats.realized_exits) || 0)} exits · ${rate} · ${reasonNetText}</div>
                    </div>
                `);
            }
        }
    }

    if (evidence.cascade_tick_fires !== undefined || evidence.adaptive_tick_fires !== undefined) {
        items.push(`
            <div class="evidence-item">
                <div class="label">Per-Tick Fires (not exits)</div>
                <div class="value">cascade ${Number(evidence.cascade_tick_fires) || 0} · adaptive ${Number(evidence.adaptive_tick_fires) || 0}</div>
            </div>
        `);
    }

    if (evidence.lookback_days) {
        items.push(`
            <div class="evidence-item">
                <div class="label">Lookback Period</div>
                <div class="value">${evidence.lookback_days} Days</div>
            </div>
        `);
    }

    if (evidence.source) {
        items.push(`
            <div class="evidence-item">
                <div class="label">Telemetry Source</div>
                <div class="value" style="font-size: 1.05em;">${escapeHtml(String(evidence.source).replace(/_/g, ' '))}</div>
            </div>
        `);
    }

    return items.join('') || '<div class="evidence-empty">No additional metrics available.</div>';
}

/**
 * Structured review choices emitted by the learning engine. These are decision
 * outcomes only: the dashboard records the status and notes with a UTC stamp;
 * it never applies config or rewrites telemetry on the server.
 */
function renderDecisionOptions(finding) {
    const options = finding?.proposed_rule?.decision_options;
    if (!Array.isArray(options) || options.length === 0) {
        return '';
    }
    return options.map(option => {
        const id = escapeHtml(option.id || '');
        const label = escapeHtml(option.label || option.id || 'Review');
        const title = escapeHtml(option.description || 'Record this review decision');
        return `
                <button class="dash-btn dash-btn-secondary"
                        onclick="handleDecision('${escapeHtml(finding.finding_id)}', '${id}')"
                        title="${title}">
                    ${label}
                </button>`;
    }).join('');
}

/**
 * Handle user decision on a finding.
 * @param {string} findingId - ID of the finding
 * @param {string} decision - 'approved' | 'modified' | 'rejected' | 'archived'
 *                             | 'expired' | 'pending_review' (restore)
 *                             | 'keep_as_is' | 'backtest_buffer' | 'fix_telemetry'
 */
async function handleDecision(findingId, decision) {
    const notes = document.getElementById(`notes-${findingId}`).value;

    if (decision === 'approved') {
        const finding = (allFindings || []).find(f => f.finding_id === findingId) || {};
        const state = deriveLearningApplyState(finding.proposed_rule, finding.config_changes, finding);
        let message = 'Approve this change? It will be queued for the bot governance refresh (profit-factor gated, revert-on-regression) — not written to config files directly.';
        if (state.isAdvisory) {
            const owners = [...new Set(state.escalations.map(e => e.owner).filter(Boolean))];
            message = owners.length
                ? `Approve this advisory? It targets the ${owners.join(', ')} ownership surface and will NOT auto-apply to the trading strategy — it is recorded and routed to that owner for review.`
                : 'Approve this candidate? It has no learning-owned, apply-eligible change — approving only records the decision (nothing is applied to the trading strategy).';
        }
        if (!confirm(message)) {
            return;
        }
    }

    try {
        const response = await fetch('/api/learning-candidates/decision', {
            method: 'POST',
            credentials: 'include',  // Send session cookie for authentication
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                finding_id: findingId,
                decision: decision,
                user_notes: notes
            })
        });

        if (response.ok) {
            showToast(`Finding ${decision} successfully!`, 'success');
            loadFindings();  // Reload to remove processed finding
        } else {
            showToast('Failed to save decision. Please try again.', 'error');
        }
    } catch (error) {
        console.error('Error saving decision:', error);
        showToast('Network error. Please check your connection.', 'error');
    }
}

// Initialize on page load
document.addEventListener('DOMContentLoaded', function() {
    // Filter change handlers
    document.getElementById('filter-priority').addEventListener('change', () => {
        renderFindings(allFindings);
    });

    document.getElementById('filter-type').addEventListener('change', () => {
        renderFindings(allFindings);
    });

    // Load findings
    loadFindings();
});
