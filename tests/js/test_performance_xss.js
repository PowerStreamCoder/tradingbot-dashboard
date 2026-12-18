/**
 * Regression test for Issue #146 F13: backend strings must be HTML-escaped
 * before being interpolated into innerHTML by the performance scorecard.
 *
 * Run with: node tests/js/test_performance_xss.js
 * Exits non-zero on failure so it can be wrapped by pytest (see
 * tests/test_performance_tab.py::test_performance_js_escapes_untrusted_strings).
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const JS = fs.readFileSync(
    path.join(__dirname, '..', '..', 'static', 'js', 'performance.js'),
    'utf8'
);

function makeEl() {
    return {
        innerHTML: '',
        innerText: '',
        className: '',
        dataset: {},
        style: {},
        onclick: null,
        appendChild() {},
    };
}

const elements = {};
const ids = [
    'tableSec605', 'tableInstCta', 'tableBuyHold', 'tableMachinery',
    'botsTableBody', 'botScopePills', 'activeBots', 'diagnosticsGrid',
    'benchmarkRadarChart',
];
ids.forEach(id => { elements[id] = makeEl(); });

// Capture Chart.js configs without pulling in the library.
let lastChartConfig = null;
global.Chart = class {
    constructor(ctx, config) { lastChartConfig = config; }
    destroy() {}
};

global.document = {
    getElementById: id => elements[id] || null,
    addEventListener() {}, // no-op: do not run the DOMContentLoaded bootstrap
    createElement: () => makeEl(),
};

// Load the client into the current context: function declarations become
// globals, while the DOMContentLoaded callback stays dormant.
vm.runInThisContext(JS, { filename: 'performance.js' });

const PAYLOAD = '<img src=x onerror=alert(1)>"';

function assert(cond, msg) {
    if (!cond) {
        console.error('FAIL:', msg);
        process.exitCode = 1;
    }
}

// 1. Benchmark table
renderBenchmarkTable('tableSec605', [{
    name: PAYLOAD, description: PAYLOAD, engine_formatted: PAYLOAD,
    benchmark_formatted: PAYLOAD, status: PAYLOAD, engine_value: 1,
}]);
let html = elements.tableSec605.innerHTML;
assert(html.includes('&lt;img src=x onerror=alert(1)&gt;'), 'benchmark name/description escaped');
assert(!html.includes('<img'), 'benchmark table has no raw <img>');
assert(!html.includes('"' + PAYLOAD), 'benchmark table has no attribute breakout');

// 2. Bots table (also exercises the scope-pill symbol injection)
renderBots([{
    symbol: PAYLOAD, strategy: PAYLOAD, status: PAYLOAD,
    status_badge: PAYLOAD, rating_grade: PAYLOAD, rating_score: 90,
    trades_count: 10, win_rate_pct: 50, net_pnl: 1, profit_factor: 1,
    sharpe_ratio: 1, max_drawdown_pct: 1, avg_slippage_per_share: 0.1,
    diagnostic_finding: PAYLOAD,
}]);
html = elements.botsTableBody.innerHTML;
assert(html.includes('&lt;img'), 'bot strings escaped');
assert(!html.includes('<img'), 'bots table has no raw <img>');
html = elements.botScopePills.innerHTML;
// Pills are built via child elements, so verify the helper directly too.
assert(escapeHtml(PAYLOAD) === '&lt;img src=x onerror=alert(1)&gt;&quot;',
    'escapeHtml handles angle brackets and double quotes');

// 3. Diagnostics (including the href attribute)
renderDiagnostics([{
    level: PAYLOAD, category: PAYLOAD, title: PAYLOAD, detail: PAYLOAD,
    recommended_action: PAYLOAD, guide_reference: PAYLOAD,
}]);
html = elements.diagnosticsGrid.innerHTML;
assert(html.includes('&lt;img'), 'diagnostic strings escaped');
assert(!html.includes('<img'), 'diagnostics have no raw <img>');
assert(!html.includes('onerror=alert(1)"'), 'diagnostic href has no attribute breakout');

// 4. F14 - unavailable radar pillars must be null (gap), not 0 (looks failing).
renderBenchmarkChart({
    execution_score: 82,
    risk_adjusted_score: null,
    expectancy_score: null,
    capital_preservation_score: 55,
});
const engineData = lastChartConfig.data.datasets[0].data;
assert(engineData[0] === 82, 'measured pillar keeps its score');
assert(engineData[1] === null, 'unavailable risk pillar is null');
assert(engineData[2] === null, 'unavailable expectancy pillar is null');
assert(engineData[3] === 55, 'measured capital pillar keeps its score');
assert(!engineData.includes(0), 'no unavailable pillar plotted as 0');

// 5. Negative currency formatting preserves minus sign
assert(formatCurrency(-123.45, true) === '-$123.45', 'negative currency keeps minus sign');
assert(formatCurrency(123.45, true) === '+$123.45', 'positive currency keeps plus sign when withSign=true');
assert(formatCurrency(-50, false) === '-$50.00', 'negative currency keeps minus sign when withSign=false');

if (!process.exitCode) {
    console.log('F13 XSS + F14 radar regression: all checks passed');
}
