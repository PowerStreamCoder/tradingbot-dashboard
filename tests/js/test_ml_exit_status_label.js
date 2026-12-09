/**
 * #646 regression: the AgentOrchestrator scorecard must not show a bare
 * "Enabled" for the dormant stub ML exit model — it surfaces the resolved
 * policy and model status (e.g. "Parity (stub)").
 *
 * Run with: node tests/js/test_ml_exit_status_label.js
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

function mlValue(metrics) {
    const subs = global.__submetrics('AgentOrchestrator', metrics);
    const entry = subs.find(s => s.label === 'ML Arbitration');
    assert(entry, 'ML Arbitration submetric missing');
    return entry.value;
}

// Dormant stub: enabled flag on, zero invocations — must say Parity (stub).
assert.strictEqual(
    mlValue({ ml_exit_arbitration_enabled: true, ml_exit_model_status: 'stub' }),
    'Parity (stub)'
);
assert.strictEqual(
    mlValue({ ml_exit_arbitration_enabled: true, ml_exit_model_status: 'stale' }),
    'Parity (stale)'
);

// Approved model: show the policy actually resolving.
assert.strictEqual(
    mlValue({
        ml_exit_arbitration_enabled: true,
        ml_exit_model_status: 'approved',
        ml_exit_arbitration_resolved_policy: 'ml_shadow',
    }),
    'ml_shadow'
);

// Legacy docs without status fields keep the old label (transient until the
// next bot publish carries the new fields).
assert.strictEqual(mlValue({ ml_exit_arbitration_enabled: true }), 'Enabled');
assert.strictEqual(mlValue({ ml_exit_arbitration_enabled: false }), 'Static');

console.log('test_ml_exit_status_label.js: all assertions passed');
