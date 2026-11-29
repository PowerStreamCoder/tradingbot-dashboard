/**
 * #194/#195: option mark provenance must change displayed confidence.
 *
 * Run with: node tests/js/test_option_mark_confidence.js
 * Wrapped by pytest in tests/test_option_mark_confidence_ui.py.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const noop = () => {};
function makeEl() {
    return {
        innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
        classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
        appendChild: noop, addEventListener: noop, querySelector: () => null,
        querySelectorAll: () => [], setAttribute: noop, value: ''
    };
}

const ROOT = path.join(__dirname, '..', '..', 'static', 'js');
const elements = {
    positionOrdersTableBody: makeEl(),
    positionOrdersStatus: makeEl(),
    createPositionBtn: makeEl()
};

const ctx = {
    console, Math, Date, Number, String, JSON, Object, Array, Boolean,
    RegExp, parseInt, parseFloat, isNaN, encodeURIComponent,
    setTimeout: noop, clearTimeout: noop, setInterval: noop, clearInterval: noop,
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }),
    Chart: class { constructor() {} destroy() {} },
    UPDATE_INTERVALS: { BOT_OVERVIEW: 1, CHART: 1, TABLES: 1, LOGS: 1 },
    Logger: { info: noop, warn: noop, error: noop, debug: noop },
    DOWNWARD_BUCKET_DISPLAY_OFFSET: 1000,
    document: {
        addEventListener: noop,
        getElementById: id => elements[id] || makeEl(),
        querySelector: () => null, querySelectorAll: () => [], createElement: makeEl
    },
    window: { addEventListener: noop, location: { hostname: 'localhost', href: '' } }
};
const sandbox = vm.createContext(ctx);
for (const name of ['config.js', 'utils.js', 'bot_focus.js']) {
    vm.runInContext(fs.readFileSync(path.join(ROOT, name), 'utf8'), sandbox, { filename: name });
}

let failed = false;
function assert(cond, msg) {
    if (!cond) { console.error('FAIL:', msg); failed = true; }
}

// 1. Published confidence wins, including old documents that only have a basis.
assert(ctx.getOptionMarkConfidence({ optionPnlConfidence: 'LIVE' }) === 'LIVE', 'published LIVE');
assert(ctx.getOptionMarkConfidence({ optionPnlConfidence: 'MODEL' }) === 'MODEL', 'published MODEL');
assert(
    ctx.getOptionMarkConfidence({ optionMtmBasis: 'BROKER_MID', optionMtmStale: true }) === 'STALE',
    'BROKER_MID + stale flag is STALE'
);
assert(ctx.getOptionMarkConfidence({ optionMtmBasis: 'STALE_BROKER_MID' }) === 'STALE', 'legacy stale basis');
assert(ctx.getOptionMarkConfidence({ optionMtmBasis: 'BLACK_SCHOLES' }) === 'MODEL', 'legacy BS basis');
assert(ctx.getOptionMarkConfidence({}) === 'UNMARKED', 'no basis is UNMARKED');

// 2. Tags are visually distinct: a model is not labelled as a broker quote.
const liveTag = ctx.optionConfidenceTag('LIVE');
const staleTag = ctx.optionConfidenceTag('STALE');
const modelTag = ctx.optionConfidenceTag('MODEL');
assert(liveTag.includes('[Broker]'), 'live tag');
assert(staleTag.includes('[Stale]') && staleTag !== liveTag, 'stale tag distinct');
assert(modelTag.includes('[Estimate]') && modelTag !== staleTag, 'model tag distinct');
assert(!modelTag.includes('[Broker]') && modelTag.includes('not a market quote'), 'model tag disclaims a quote');

// 3. The rendered positions table downgrades a model-derived option gain.
ctx.CONFIG = { botId: 4, symbol: 'NVDA' };
const botData = {
    bucket1: {
        entryPrice: 100, quantity: 100, currentPrice: 100, side: 'long',
        unrealizedPnL: 0, optionSold: true, optionPremium: 200,
        optionCurrentValue: 150, optionStrike: 105, optionExpiration: '2026-12-18',
        optionMtmBasis: 'BLACK_SCHOLES', optionPnlConfidence: 'MODEL'
    }
};
ctx.updatePositionOrdersTable(botData);
const html = elements.positionOrdersTableBody.innerHTML;
assert(html.includes('[Estimate]'), 'table shows estimate tag for model mark');
assert(html.includes('option mark'), 'table labels the uncertain P&L component');
assert(!html.includes('[Broker]'), 'table does not claim a broker mark for a model');

if (failed) process.exitCode = 1;
else console.log('option mark confidence JS tests passed');
