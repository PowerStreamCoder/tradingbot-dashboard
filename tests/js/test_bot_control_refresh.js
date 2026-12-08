/**
 * Regression test: Phase-5 bot control handlers must refresh via fetchInitialData()
 * instead of calling undefined fetchData(), which caused ReferenceError to be caught
 * and displayed as "Error contacting bot control API: fetchData is not defined".
 *
 * Run with: node tests/js/test_bot_control_refresh.js
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const noop = () => {};
function makeEl() {
    return {
        innerHTML: '',
        textContent: '',
        className: '',
        dataset: {},
        style: {},
        value: '',
        checked: false,
        disabled: false,
        classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
        appendChild: noop,
        addEventListener: noop,
        querySelector: () => null,
        querySelectorAll: () => [],
        setAttribute: noop,
        getAttribute: () => null,
    };
}

const ROOT = path.join(__dirname, '..', '..', 'static', 'js');
const notifications = [];
const fetchCalls = [];
let fetchInitialDataCalls = 0;

const elements = {
    modalConfirmGraduateBtn: makeEl(),
    'modal-graduate-alert': makeEl(),
    'modal-graduate-alert-text': makeEl(),
    graduateLiveModal: makeEl(),
    modalConfirmFlattenBtn: makeEl(),
    emergencyFlattenModal: makeEl(),
};

const ctx = {
    console,
    Math,
    Date,
    Number,
    String,
    JSON,
    Object,
    Array,
    Boolean,
    RegExp,
    Promise,
    parseInt,
    parseFloat,
    isNaN,
    encodeURIComponent,
    setTimeout: noop,
    clearTimeout: noop,
    setInterval: noop,
    clearInterval: noop,
    confirm: () => true,
    localStorage: { getItem: () => null, setItem: noop },
    fetch: (url, opts) => {
        fetchCalls.push({ url, opts });
        return Promise.resolve({
            ok: true,
            status: 200,
            json: () => Promise.resolve({ status: 'success', cleared: true }),
        });
    },
    Chart: class {
        constructor() {}
        destroy() {}
    },
    UPDATE_INTERVALS: { BOT_OVERVIEW: 1, CHART: 1, TABLES: 1, LOGS: 1 },
    Logger: { info: noop, warn: noop, error: noop, debug: noop },
    DOWNWARD_BUCKET_DISPLAY_OFFSET: 1000,
    document: {
        body: makeEl(),
        addEventListener: noop,
        getElementById: id => elements[id] || makeEl(),
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: makeEl,
    },
    window: { addEventListener: noop, location: { hostname: 'localhost', href: '' } },
};

const sandbox = vm.createContext(ctx);
for (const name of ['config.js', 'utils.js', 'bot_focus.js']) {
    vm.runInContext(fs.readFileSync(path.join(ROOT, name), 'utf8'), sandbox, { filename: name });
}

// Spy on notification and refresh functions while keeping the real handlers intact.
vm.runInContext(
    `
    showNotification = (msg, type) => { notifications.push({ msg, type }); };
    loadBotConfig = async () => true;
    fetchInitialData = async () => {
        fetchInitialDataCalls += 1;
        return undefined;
    };
    function _setConfig(cfg) { CONFIG = cfg; }
    `,
    Object.assign(sandbox, { notifications, fetchInitialDataCalls })
);

function assert(cond, msg) {
    if (!cond) {
        console.error('FAIL:', msg);
        process.exitCode = 1;
    }
}

async function run() {
    // 1. Enable disabled msft_sma and insw_sma bots
    for (const bot of [
        { botName: 'msft_sma', symbol: 'MSFT', botId: 5, enabled: false },
        { botName: 'insw_sma', symbol: 'INSW', botId: 9, enabled: false },
    ]) {
        notifications.length = 0;
        fetchCalls.length = 0;
        const before = sandbox.fetchInitialDataCalls;
        sandbox._setConfig({ ...bot });
        await sandbox.handleToggleEnableBot();

        assert(
            fetchCalls.some(c => c.url === `/api/bot-control/bots/${bot.botName}/enable`),
            `expected enable POST for ${bot.botName}`
        );
        assert(
            !notifications.some(n => n.type === 'error'),
            `unexpected error notification for ${bot.botName}: ${JSON.stringify(notifications)}`
        );
        assert(
            notifications.some(n => n.type === 'success' && n.msg.includes('enabled successfully')),
            `expected success notification for ${bot.botName}`
        );
        assert(
            sandbox.fetchInitialDataCalls === before + 1,
            `expected fetchInitialData to be called for ${bot.botName}`
        );
    }

    // 2. Verify the other 4 Phase-5 handlers also refresh via fetchInitialData without error
    const handlers = [
        ['executeGraduateLive', () => sandbox.executeGraduateLive()],
        ['handleDemoteBot', () => sandbox.handleDemoteBot()],
        ['executeEmergencyFlatten', () => sandbox.executeEmergencyFlatten()],
        ['handleResetOverride', () => sandbox.handleResetOverride()],
    ];
    for (const [label, fn] of handlers) {
        notifications.length = 0;
        const before = sandbox.fetchInitialDataCalls;
        sandbox._setConfig({ botName: 'insw_sma', symbol: 'INSW', botId: 9, enabled: true });
        await fn();
        assert(
            !notifications.some(n => n.type === 'error'),
            `unexpected error notification in ${label}: ${JSON.stringify(notifications)}`
        );
        assert(
            sandbox.fetchInitialDataCalls === before + 1,
            `expected fetchInitialData to be called in ${label}`
        );
    }

    if (!process.exitCode) {
        console.log('bot_control_refresh JS tests passed');
    }
}

run().catch(err => {
    console.error('FAIL: unhandled error:', err);
    process.exitCode = 1;
});
