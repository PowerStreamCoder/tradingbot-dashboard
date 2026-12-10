/**
 * bots#544: the AgentOrchestrator scorecard submetrics must surface the
 * Monte Carlo resolved mode (Off / Shadow / Gate), never a bare Enabled,
 * plus evaluation/defer counts and fleet-max probabilities.
 *
 * Run with: node tests/js/test_mc_orchestrator_card.js
 * Exits non-zero on failure.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const JS = fs.readFileSync(
    path.join(__dirname, '..', '..', 'static', 'js', 'agent_efficiency.js'),
    'utf8'
);

global.document = {
    addEventListener() {}, // keep the DOMContentLoaded bootstrap dormant
    getElementById: () => null,
};
global.window = global;

vm.runInThisContext(JS + '\nglobal.__submetrics = getAgentSubmetrics;');

function subMap(metrics) {
    const subs = global.__submetrics('AgentOrchestrator', metrics);
    return Object.fromEntries(subs.map(s => [s.label, s.value]));
}

// Shadow (default-on paper recording): mode reads Shadow, counts render.
let m = subMap({
    mc_enabled: true, mc_shadow_mode: true, mc_gate_active: false,
    mc_evaluations: 42, mc_gate_defers: 0,
    mc_last_p_assignment: 0.317, mc_last_p_stop_hit: 0.446,
});
assert.strictEqual(m['MC Simulation'], 'Shadow (recording)');
assert.strictEqual(m['MC Evaluations'], '42');
assert.strictEqual(m['MC Gate Defers'], '0');
assert.strictEqual(m['Max P(Assignment)'], '31.7%');
assert.strictEqual(m['Max P(Stop Hit)'], '44.6%');

// Gate live for TOTAL_RETURN: mode says so, defers render.
m = subMap({
    mc_enabled: true, mc_shadow_mode: false, mc_gate_active: true,
    mc_evaluations: 10, mc_gate_defers: 3,
    mc_last_p_assignment: 0.9, mc_last_p_stop_hit: 0.1,
});
assert.strictEqual(m['MC Simulation'], 'Gate (TOTAL_RETURN)');
assert.strictEqual(m['MC Gate Defers'], '3');
assert.strictEqual(m['Max P(Assignment)'], '90.0%');

// Disabled / legacy metrics (no mc_* keys): Off, zeroed, N/A probabilities.
m = subMap({});
assert.strictEqual(m['MC Simulation'], 'Off');
assert.strictEqual(m['MC Evaluations'], '0');
assert.strictEqual(m['Max P(Assignment)'], 'N/A');

console.log('test_mc_orchestrator_card.js: all assertions passed');
