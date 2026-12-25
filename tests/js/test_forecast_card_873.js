/**
 * #873 visualization: MarketForecastAgent situation card (mode/status
 * honesty, daily coverage line) in the Agent Efficiency board.
 *
 * Run with: node tests/js/test_forecast_card_873.js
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
    const subs = global.__submetrics('MarketForecastAgent', metrics);
    return Object.fromEntries(subs.map(s => [s.label, s.value]));
}

// Shadow collection on an unapproved artifact: mode carries its status,
// validation reads Not approved, daily coverage is explicit.
let m = subMap({
    forecast_mode: 'shadow',
    forecast_model_version: 'mf-v1-cde0f4ef',
    forecast_model_status: 'unapproved',
    forecast_model_approved: false,
    forecast_candidates_scored: 15,
    forecast_bots_reporting: 2,
    forecast_daily_date: '2026-12-25',
    forecast_daily_total: 3,
    forecast_daily_with_forecast: 2,
    forecast_daily_coverage_pct: 66.7,
    forecast_daily_mean_p_up: 0.55,
    forecast_daily_mean_expected_r: 0.1,
});
assert.strictEqual(m['Mode'], 'shadow (unapproved)');
assert.strictEqual(m['Model'], 'mf-v1-cde0f4ef');
assert.strictEqual(m['Validation'], 'Not approved');
assert.strictEqual(m['Candidates Scored'], '15');
assert.strictEqual(m['Reporting Bots'], '2');
assert.strictEqual(m['Candidates 2026-12-25'], '2 / 3');
assert.strictEqual(m['Daily Coverage'], '66.7%');
assert.strictEqual(m['Daily Mean p_up'], '55.0%');
assert.strictEqual(m['Daily Mean Exp. R'], '0.10');

// No bot reporting yet: honest Not reporting, no invented numbers.
m = subMap({});
assert.strictEqual(m['Mode'], 'Not reporting');
assert.strictEqual(m['Model'], '—');
assert.strictEqual(m['Validation'], 'Not approved');
assert.strictEqual(m['Candidates Scored'], '—');
assert.strictEqual(m['Daily Coverage'], '—');

// Approved artifact (future promotion): bare mode, Approved validation.
m = subMap({
    forecast_mode: 'live',
    forecast_model_version: 'mf-v2-00000000',
    forecast_model_status: 'approved',
    forecast_model_approved: true,
    forecast_candidates_scored: 900,
    forecast_bots_reporting: 6,
    forecast_daily_date: '2026-12-25',
    forecast_daily_total: 40,
    forecast_daily_with_forecast: 40,
    forecast_daily_coverage_pct: 100,
    forecast_daily_mean_p_up: 0.61,
    forecast_daily_mean_expected_r: 0.25,
});
assert.strictEqual(m['Mode'], 'live');
assert.strictEqual(m['Validation'], 'Approved');
assert.strictEqual(m['Daily Coverage'], '100%');

console.log('test_forecast_card_873.js: all assertions passed');
