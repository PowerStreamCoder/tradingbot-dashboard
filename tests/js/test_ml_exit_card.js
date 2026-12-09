/**
 * #646 visualization: the dedicated MLExitArbitrator scorecard submetrics
 * (resolved policy, invocations, bypasses, samples, profit heads,
 * validation, trained date).
 *
 * Run with: node tests/js/test_ml_exit_card.js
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
    const subs = global.__submetrics('MLExitArbitrator', metrics);
    return Object.fromEntries(subs.map(s => [s.label, s.value]));
}

// Dormant stub: everything reads honestly, trained date is an em dash.
let m = subMap({
    ml_exit_arbitration_resolved_policy: 'parity',
    ml_arbitration_invocations: 0,
    ml_critical_bypass_count: 0,
    ml_exit_model_sample_count: 0,
    ml_exit_model_profit_head_count: 0,
    ml_exit_model_validation_approved: false,
    ml_exit_model_trained_at: 0,
});
assert.strictEqual(m['Resolved Policy'], 'parity');
assert.strictEqual(m['Invocations'], '0');
assert.strictEqual(m['Critical Bypasses'], '0');
assert.strictEqual(m['Model Samples'], '0');
assert.strictEqual(m['Profit Heads'], '0');
assert.strictEqual(m['Validation'], 'Not approved');
assert.strictEqual(m['Trained'], '—');

// Approved shadow model: policy, counts, validation, and trained date render.
m = subMap({
    ml_exit_arbitration_resolved_policy: 'ml_shadow',
    ml_arbitration_invocations: 137,
    ml_critical_bypass_count: 41,
    ml_exit_model_sample_count: 955,
    ml_exit_model_profit_head_count: 4,
    ml_exit_model_validation_approved: true,
    ml_exit_model_trained_at: 1727000000,
});
assert.strictEqual(m['Resolved Policy'], 'ml_shadow');
assert.strictEqual(m['Invocations'], '137');
assert.strictEqual(m['Critical Bypasses'], '41');
assert.strictEqual(m['Model Samples'], '955');
assert.strictEqual(m['Profit Heads'], '4');
assert.strictEqual(m['Validation'], 'Approved');
assert.strictEqual(m['Trained'], '2024-09-22');

console.log('test_ml_exit_card.js: all assertions passed');
