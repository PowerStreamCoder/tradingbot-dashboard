/**
 * Bot Focus Dashboard - Frontend JavaScript
 * Handles real-time updates, chart rendering, and data fetching
 * Symbol-agnostic: Loads bot configuration dynamically from API
 * Version: 2.0.0 - Code review fixes applied
 */

// Configuration (will be loaded dynamically from /api/bot-configs)
let CONFIG = null;
let configReady = false;
let configVersion = null;

// Default configuration template (used if API fails)
const DEFAULT_CONFIG = {
    botId: 1,
    symbol: '⚠️ CONFIG ERROR',
    botName: 'unknown',
    updateInterval: UPDATE_INTERVALS.BOT_OVERVIEW,
    chartUpdateInterval: UPDATE_INTERVALS.CHART,
    tablesUpdateInterval: UPDATE_INTERVALS.TABLES,
    logsUpdateInterval: UPDATE_INTERVALS.LOGS,
    apiEndpoints: API_ENDPOINTS
};

// State
let priceChart = null;
let updateTimer = null;
let chartTimer = null;
let tablesTimer = null;
let logsTimer = null;
let lastUpdateTimestamps = {
    positions: 0,
    orders: 0,
    logs: 0
};

// Cache DOM elements (optimization - avoid repeated queries)
const ELEMENTS = {};

// v5.0.0: Profile cache to reduce API calls
// Cache profile for 60 seconds to avoid fetching on every trade history update
let _profileCache = {
    value: null,           // Current profile ("paper" or "live")
    timestamp: 0,          // Last fetch time
    ttl: 60000             // Cache TTL: 60 seconds
};

let isSessionExpiredNotified = false;

/**
 * Handle expired session across any API call in dashboard
 */
function handleSessionExpired() {
    if (isSessionExpiredNotified) return;
    isSessionExpiredNotified = true;

    Logger.warn('BotFocus', 'Session expired (HTTP 401) - prompting user to log in');

    // Stop all polling timers
    if (typeof stopAllTimers === 'function') {
        stopAllTimers();
    }

    // Complete loading states to avoid stuck spinners
    if (typeof completeSectionSwitchLoading === 'function' && typeof BOT_SECTION_CONFIG !== 'undefined') {
        Object.keys(BOT_SECTION_CONFIG).forEach(secKey => completeSectionSwitchLoading(secKey, true));
    }

    // Display banner
    if (typeof document !== 'undefined' && document.body) {
        const existingBanner = document.getElementById('sessionExpiredBanner');
        if (!existingBanner) {
            const banner = document.createElement('div');
            banner.id = 'sessionExpiredBanner';
            banner.style.cssText = 'position: fixed; top: 0; left: 0; right: 0; z-index: 100000; background: #e53e3e; color: white; padding: 14px 20px; text-align: center; font-weight: 600; font-size: 15px; box-shadow: 0 4px 12px rgba(0,0,0,0.5); display: flex; align-items: center; justify-content: center; gap: 15px;';
            banner.innerHTML = `
                <span>⚠️ Session expired. Please log in again to view live bot data.</span>
                <button id="reloginBtn" style="background: white; color: #e53e3e; border: none; padding: 6px 16px; border-radius: 4px; font-weight: bold; cursor: pointer;">Log In</button>
            `;
            document.body.prepend(banner);

            document.getElementById('reloginBtn')?.addEventListener('click', () => {
                window.location.reload();
            });
        }
    }

    if (typeof showError === 'function') {
        showError('Session Expired', 'Your session has expired. Please log in again.');
    }
}

/**
 * Load bot configuration from API
 * Fetches /api/bot-configs and populates bot selector dropdown
 *
 * @returns {Promise<boolean>} True if successful, false on error
 * @throws Never throws - handles errors internally
 * @sideEffects Sets global CONFIG, configReady flag, configVersion, populates bot selector
 */
async function loadBotConfig() {
    try {
        const response = await fetch(API_ENDPOINTS.BOT_CONFIGS, {
            credentials: 'include'
        });

        if (response.status === 401) {
            handleSessionExpired();
            return false;
        }

        if (!response.ok) {
            throw new Error(`API returned ${response.status}: ${response.statusText}`);
        }

        const data = await response.json();

        // Check for API error
        if (data.error) {
            Logger.error('BotFocus', 'Configuration error from API', data.error);
            showError('Configuration Error', data.error);
            useFallbackConfig();
            return false;
        }

        // Validate data structure
        if (!data.bots || !Array.isArray(data.bots)) {
            Logger.error('BotFocus', 'Invalid API response structure', data);
            showError('Configuration Error', 'Invalid response from API - missing bots array');
            useFallbackConfig();
            return false;
        }

        const activeBots = data.bots.filter(b => b.enabled);

        if (!data.bots || data.bots.length === 0) {
            Logger.warn('BotFocus', 'No bots found in configuration');
            showError('No Bots', 'No bots found in configuration. Please check bots.json.');
            useFallbackConfig();
            return false;
        }

        // Check if user specified a bot via URL parameter or saved preference
        const urlParams = new URLSearchParams(window.location.search);
        const queryBot = urlParams.get('bot') || urlParams.get('client_id');
        const querySymbol = urlParams.get('symbol');

        let selectedBot = null;
        if (queryBot || querySymbol) {
            const matched = data.bots.find(b => {
                if (queryBot) {
                    const parsedId = parseInt(queryBot);
                    if (!isNaN(parsedId) && b.client_id === parsedId) return true;
                    if (b.name && b.name.toLowerCase() === queryBot.toLowerCase()) return true;
                    if (b.symbol && b.symbol.toLowerCase() === queryBot.toLowerCase()) return true;
                    if (b.script && b.script.toLowerCase().includes(queryBot.toLowerCase())) return true;
                }
                if (querySymbol) {
                    if (b.symbol && b.symbol.toUpperCase() === querySymbol.toUpperCase()) return true;
                }
                return false;
            });
            if (matched) {
                selectedBot = matched;
                localStorage.setItem('selectedBotId', selectedBot.client_id.toString());
            }
        }

        if (!selectedBot) {
            const savedBotId = localStorage.getItem('selectedBotId');
            if (savedBotId) {
                const preferredBot = data.bots.find(b => b.client_id === parseInt(savedBotId));
                if (preferredBot) {
                    selectedBot = preferredBot;
                }
            }
        }

        if (!selectedBot) {
            selectedBot = activeBots[0] || data.bots[0]; // Default to first active bot, or first bot
        }

        // Fetch current profile early (paper vs live)
        let currentProfile = 'paper';
        try {
            currentProfile = await getCurrentProfile();
        } catch (e) {
            Logger.warn('BotFocus', 'Failed to fetch current profile for bot selector', e);
        }

        // Clear stale local fleetPaused flag when live bot_status reports active bots trading
        if (localStorage.getItem('fleetPaused') === 'true' &&
            activeBots.some(b => b.is_trading === true || b.status === 'active')) {
            localStorage.setItem('fleetPaused', 'false');
        }

        // Populate bot selector dropdown
        populateBotSelector(activeBots, data.bots, currentProfile);

        // Validate required fields
        const requiredFields = ['client_id', 'symbol', 'name', 'script'];
        const missingFields = requiredFields.filter(field => !selectedBot[field]);

        if (missingFields.length > 0) {
            Logger.error('BotFocus', 'Invalid bot configuration - missing fields', missingFields);
            showError(
                'Invalid Bot Configuration',
                `Missing required fields: ${missingFields.join(', ')}`
            );
            useFallbackConfig();
            return false;
        }

        // Build configuration (Phase 5 / Issue #113)
        CONFIG = {
            botId: selectedBot.client_id,  // Use client_id as bot_id for Firestore queries
            symbol: selectedBot.symbol.toUpperCase(),  // Normalize symbol
            botName: selectedBot.name,
            strategy: selectedBot.strategy || 'unknown',
            enabled: selectedBot.enabled !== false,
            status: selectedBot.status || (selectedBot.enabled === false ? 'disabled' : (selectedBot.is_trading === false ? 'paused' : 'active')),
            profile: selectedBot.profile || selectedBot.trading_mode || currentProfile || 'paper',
            trading_mode: selectedBot.trading_mode || selectedBot.profile || currentProfile || 'paper',
            is_overridden: !!selectedBot.is_overridden,
            isPaused: selectedBot.paused === true || selectedBot.status === 'paused' || (selectedBot.is_trading === false) || (localStorage.getItem('fleetPaused') === 'true'),
            tradingProfile: selectedBot.profile || selectedBot.trading_mode || currentProfile || 'paper',
            updateInterval: UPDATE_INTERVALS.BOT_OVERVIEW,
            chartUpdateInterval: UPDATE_INTERVALS.CHART,
            tablesUpdateInterval: UPDATE_INTERVALS.TABLES,
            logsUpdateInterval: UPDATE_INTERVALS.LOGS,
            apiEndpoints: API_ENDPOINTS
        };

        // Store version for update detection
        configVersion = data.version || Date.now();
        configReady = true;

        Logger.info('BotFocus', 'Bot configuration loaded', CONFIG);

        // Cache config to localStorage for offline fallback
        try {
            localStorage.setItem('lastGoodConfig', JSON.stringify({
                symbol: CONFIG.symbol,
                botId: CONFIG.botId,
                botName: CONFIG.botName,
                timestamp: Date.now()
            }));
        } catch (e) {
            Logger.warn('BotFocus', 'Failed to cache config to localStorage', e);
        }

        // Update page title and symbol references
        updateSymbolReferences();
        updatePerBotControls(selectedBot);

        return true;

    } catch (error) {
        Logger.error('BotFocus', 'Failed to load bot configuration', error);
        showError('Configuration Load Failed', `Could not load bot configuration: ${error.message}. Check console for details.`);
        useFallbackConfig();
        return false;
    }
}

/**
 * Populate bot selector dropdown with all bots
 * @param {Array} activeBots - Enabled bots
 * @param {Array} allBots - All bots (enabled and disabled)
 */
/**
 * Populate bot selector dropdown with all bots (both native and custom styled dropdown)
 * @param {Array} activeBots - Enabled bots
 * @param {Array} allBots - All bots (enabled and disabled)
 * @param {string} [profile] - Current trading mode ('paper' or 'live')
 */
function populateBotSelector(activeBots, allBots, profile) {
    window._lastBotsData = { activeBots, allBots };
    const selector = document.getElementById('botSelector');
    const customMenu = document.getElementById('customBotMenu');
    const customTrigger = document.getElementById('customBotSelect');

    if (!selector) {
        Logger.warn('BotFocus', 'Bot selector element not found');
        return;
    }

    // Clear existing options
    selector.innerHTML = '';
    if (customMenu) {
        customMenu.innerHTML = '';
    }

    const currentProfile = profile || _profileCache.value || 'paper';

    const savedBotId = localStorage.getItem('selectedBotId');
    const currentSelectedId = (CONFIG && CONFIG.botId) ? CONFIG.botId : (savedBotId ? parseInt(savedBotId) : (activeBots[0]?.client_id || allBots[0]?.client_id || 1));

    // The bot selector dropdown remains unchanged and shows all active bots
    const filteredActiveBots = activeBots;

    // Add enabled bots
    const isFleetPaused = localStorage.getItem('fleetPaused') === 'true';
    if (filteredActiveBots.length > 0) {
        filteredActiveBots.forEach(bot => {
            const botMode = (bot.profile || bot.trading_mode || currentProfile || 'paper').toLowerCase();
            const modeBadgeHtml = `<span class="custom-bot-option-mode ${botMode}">${botMode.toUpperCase()}</span>`;
            // 1. Native option (for fallback and test compatibility)
            const isPaused = bot.paused === true || bot.status === 'paused' || (bot.is_trading === false) || isFleetPaused;
            const option = document.createElement('option');
            option.value = bot.client_id;
            option.textContent = `${bot.symbol} - ${bot.name} [${botMode.toUpperCase()}]`;
            if (isPaused) {
                option.textContent += ' (paused)';
            }
            if (bot.capital_override) {
                option.textContent += ` ($${(bot.capital_override / 1000).toFixed(0)}k)`;
            }
            selector.appendChild(option);

            // 2. Custom dropdown option card
            if (customMenu) {
                const isSelected = bot.client_id === currentSelectedId;
                const optCard = document.createElement('div');
                optCard.className = `custom-bot-option ${isSelected ? 'selected' : ''}`;
                optCard.setAttribute('data-client-id', bot.client_id);
                optCard.setAttribute('role', 'option');
                optCard.setAttribute('aria-selected', isSelected ? 'true' : 'false');

                const symClass = bot.symbol.toLowerCase();
                const stratText = bot.strategy === 'sma_crossover' ? 'SMA 5/20 Crossover' : (bot.strategy || 'Trend Strategy');
                const capText = bot.capital_override ? `$${(bot.capital_override / 1000).toFixed(0)}k` : '';
                const rawStatus = bot.enabled === false ? 'disabled' : (bot.status || (isPaused ? 'paused' : 'active')).toLowerCase();
                optCard.setAttribute('data-bot-status', rawStatus);
                const dotClass = (rawStatus === 'disabled' || rawStatus === 'offline') ? 'custom-bot-option-status-dot disabled' : (isPaused ? 'custom-bot-option-status-dot paused' : 'custom-bot-option-status-dot active');
                const statusClass = (rawStatus === 'disabled' || rawStatus === 'offline') ? rawStatus : (isPaused ? 'paused' : 'active');
                const statusText = rawStatus === 'disabled' ? 'DISABLED' : (rawStatus === 'offline' ? 'OFFLINE' : (isPaused ? 'PAUSED' : 'ACTIVE'));
                const statusTitle = rawStatus === 'disabled' ? 'Bot is disabled' : (rawStatus === 'offline' ? 'Bot is offline (no recent heartbeat)' : (isPaused ? 'Bot is paused (trading suspended)' : 'Bot is active and trading'));
                const pausedBadge = isPaused ? '<span class="custom-bot-option-badge paused" style="display:none;">PAUSED</span>' : '';

                optCard.innerHTML = `
                    <div class="custom-bot-option-left">
                        <span class="custom-bot-option-symbol-badge ${symClass}">${bot.symbol}</span>
                        <div class="custom-bot-option-details">
                            <span class="custom-bot-option-name">${bot.name}</span>
                            <span class="custom-bot-option-desc">${stratText}</span>
                        </div>
                    </div>
                    <div class="custom-bot-option-right">
                        ${capText ? `<span class="custom-bot-option-capital">${capText}</span>` : ''}
                        ${modeBadgeHtml}
                        <span class="custom-bot-status-pill ${statusClass}" title="${statusTitle}">
                            <span class="${dotClass}" title="${statusTitle}"></span>
                            <span class="custom-bot-status-label">${statusText}</span>
                        </span>
                        ${pausedBadge}
                        <span class="custom-bot-option-check">✓</span>
                    </div>
                `;

                optCard.addEventListener('click', (e) => {
                    e.stopPropagation();
                    selectCustomBot(bot);
                });

                customMenu.appendChild(optCard);
            }
        });
    }

    // Add disabled bots if any (selectable with clear disabled styling)
    const disabledBots = allBots.filter(b => !b.enabled);
    if (disabledBots.length > 0) {
        const disabledGroup = document.createElement('optgroup');
        disabledGroup.label = '── Disabled ──';
        disabledBots.forEach(bot => {
            const botMode = (bot.profile || bot.trading_mode || currentProfile || 'paper').toLowerCase();
            const option = document.createElement('option');
            option.value = bot.client_id;
            option.textContent = `${bot.symbol} - ${bot.name} (disabled)`;
            option.style.color = '#a0aec0';
            disabledGroup.appendChild(option);

            if (customMenu) {
                const isSelected = bot.client_id === currentSelectedId;
                const optCard = document.createElement('div');
                optCard.className = `custom-bot-option disabled ${isSelected ? 'selected' : ''}`;
                optCard.setAttribute('data-client-id', bot.client_id);
                optCard.setAttribute('data-bot-status', 'disabled');
                optCard.setAttribute('role', 'option');
                optCard.setAttribute('aria-selected', isSelected ? 'true' : 'false');
                const symClass = (bot.symbol || '').toLowerCase();
                const stratText = bot.strategy === 'sma_crossover' ? 'SMA 5/20 Crossover' : (bot.strategy || 'Trend Strategy');
                optCard.innerHTML = `
                    <div class="custom-bot-option-left">
                        <span class="custom-bot-option-symbol-badge ${symClass}">${bot.symbol}</span>
                        <div class="custom-bot-option-details">
                            <span class="custom-bot-option-name">${bot.name}</span>
                            <span class="custom-bot-option-desc">${stratText} (disabled)</span>
                        </div>
                    </div>
                    <div class="custom-bot-option-right">
                        <span class="custom-bot-option-mode ${botMode}">${botMode.toUpperCase()}</span>
                        <span class="custom-bot-status-pill disabled" title="Bot is disabled">
                            <span class="custom-bot-option-status-dot disabled" title="Disabled"></span>
                            <span class="custom-bot-status-label">DISABLED</span>
                        </span>
                        <span class="custom-bot-option-check">✓</span>
                    </div>
                `;

                optCard.addEventListener('click', (e) => {
                    e.stopPropagation();
                    selectCustomBot(bot);
                });

                customMenu.appendChild(optCard);
            }
        });
        selector.appendChild(disabledGroup);
    }

    // Set selected value if active bot or saved preference exists
    if (currentSelectedId) {
        selector.value = currentSelectedId.toString();
    }

    // Synchronize header trigger status with selected bot
    const selectedBot = (allBots && allBots.find(b => b.client_id === currentSelectedId)) || activeBots.find(b => b.client_id === currentSelectedId) || activeBots[0] || (allBots && allBots[0]);
    if (selectedBot) {
        const selectedIsPaused = selectedBot.paused === true || selectedBot.status === 'paused' || (selectedBot.is_trading === false) || isFleetPaused;
        syncBotStatusUI(selectedBot.client_id, !selectedIsPaused, isFleetPaused, selectedBot.status);
    }

    // Setup custom trigger click listener (once)
    if (customTrigger && !customTrigger.dataset.listenerAttached) {
        customTrigger.dataset.listenerAttached = 'true';
        customTrigger.addEventListener('click', (e) => {
            e.stopPropagation();
            toggleCustomBotMenu();
        });

        customTrigger.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                toggleCustomBotMenu();
            } else if (e.key === 'Escape') {
                closeCustomBotMenu();
            }
        });

        // Close on click outside
        document.addEventListener('click', (e) => {
            const wrapper = document.getElementById('customBotSelectorWrapper');
            if (wrapper && !wrapper.contains(e.target)) {
                closeCustomBotMenu();
            }
        });
    }

    Logger.info('BotFocus', `Bot selector populated with ${activeBots.length} active bots, ${disabledBots.length} disabled`);
}

/**
 * Refresh bot configurations from API and update the selector dropdown.
 * If targetBotId is provided, switches active monitoring to that bot.
 *
 * @param {number|string|null} targetBotId - Optional bot client_id or symbol to switch to
 * @returns {Promise<boolean>}
 */
async function refreshBotSelector(targetBotId = null) {
    try {
        const response = await fetch(`${API_ENDPOINTS.BOT_CONFIGS}?_t=${Date.now()}`, {
            credentials: 'include'
        });
        if (!response.ok) return false;
        const data = await response.json();
        if (!data.bots || !Array.isArray(data.bots)) return false;

        const activeBots = data.bots.filter(b => b.enabled);
        if (data.bots.length === 0) return false;

        configVersion = data.version || Date.now();

        // Repopulate selector options (both native select and custom dropdown menu)
        populateBotSelector(activeBots, data.bots);

        if (targetBotId != null) {
            const targetParsed = parseInt(targetBotId);
            const target = data.bots.find(b => {
                if (!isNaN(targetParsed) && b.client_id === targetParsed) return true;
                if (b.symbol && b.symbol.toUpperCase() === String(targetBotId).toUpperCase()) return true;
                return false;
            });

            if (target) {
                const selector = document.getElementById('botSelector');
                if (selector) {
                    selector.value = target.client_id.toString();
                }
                localStorage.setItem('selectedBotId', target.client_id.toString());
                if (window.history && window.history.replaceState) {
                    const newUrl = new URL(window.location);
                    newUrl.searchParams.delete('show');
                    newUrl.searchParams.set('bot', target.client_id.toString());
                    window.history.replaceState({}, '', newUrl);
                }
                await handleBotSelectorChange({ target: { value: target.client_id } });
                return true;
            }
        }
        return true;
    } catch (e) {
        Logger.warn('BotFocus', 'Failed to refresh bot selector', e);
        return false;
    }
}
window.refreshBotSelector = refreshBotSelector;
window.loadBotConfig = loadBotConfig;

/**
 * Toggle the custom bot dropdown menu open/closed
 */
function toggleCustomBotMenu() {
    const customMenu = document.getElementById('customBotMenu');
    const customTrigger = document.getElementById('customBotSelect');
    if (!customMenu || !customTrigger) return;

    const isOpen = customMenu.style.display === 'flex' || customMenu.style.display === 'block';
    if (isOpen) {
        closeCustomBotMenu();
    } else {
        customMenu.style.display = 'flex';
        customTrigger.classList.add('open');
        customTrigger.setAttribute('aria-expanded', 'true');
    }
}

/**
 * Close the custom bot dropdown menu
 */
function closeCustomBotMenu() {
    const customMenu = document.getElementById('customBotMenu');
    const customTrigger = document.getElementById('customBotSelect');
    if (customMenu) {
        customMenu.style.display = 'none';
    }
    if (customTrigger) {
        customTrigger.classList.remove('open');
        customTrigger.setAttribute('aria-expanded', 'false');
    }
}

/**
 * Synchronize bot status visualization across the header trigger and all dropdown options
 * Ensures header indicator/pill and dropdown items are always in 100% agreement.
 * @param {number|string} [botId] - Client ID of currently selected or updated bot
 * @param {boolean} [isActive] - Whether the bot is actively trading
 * @param {boolean} [fleetPaused] - Whether the entire fleet is paused
 * @param {string} [statusOverride] - Optional explicit status string ('active', 'paused', 'offline', 'disabled')
 */
function syncBotStatusUI(botId, isActive, fleetPaused, statusOverride) {
    const isFleetPaused = fleetPaused !== undefined ? !!fleetPaused : (localStorage.getItem('fleetPaused') === 'true');
    
    let resolvedStatus = 'active';
    if (statusOverride) {
        resolvedStatus = statusOverride.toLowerCase();
    } else if (CONFIG && CONFIG.enabled === false) {
        resolvedStatus = 'disabled';
    } else if (CONFIG && CONFIG.status === 'offline') {
        resolvedStatus = 'offline';
    } else if (isFleetPaused || (isActive === false)) {
        resolvedStatus = 'paused';
    } else {
        resolvedStatus = 'active';
    }

    const isPaused = resolvedStatus === 'paused' || isFleetPaused;
    const isMuted = resolvedStatus === 'disabled' || resolvedStatus === 'offline';
    const statusClass = isMuted ? 'disabled' : (isPaused ? 'paused' : 'active');
    const statusText = resolvedStatus.toUpperCase();
    const statusTitle = resolvedStatus === 'disabled' ? 'Bot is disabled' : (resolvedStatus === 'offline' ? 'Bot is offline (no recent heartbeat)' : (isPaused ? 'Bot is paused (trading suspended)' : 'Bot is active and trading'));

    // 1. Update header trigger status pill, label, and indicator
    const customIndicator = document.getElementById('customBotIndicator') || document.querySelector('#customBotSelect .custom-bot-indicator');
    const customStatusPill = document.getElementById('customBotStatusPill');
    const customStatusLabel = document.getElementById('customBotStatusLabel');

    if (customIndicator) {
        customIndicator.className = `custom-bot-indicator ${statusClass}`;
        customIndicator.title = statusTitle;
    }
    if (customStatusPill) {
        customStatusPill.className = `custom-bot-status-pill ${statusClass}`;
        customStatusPill.title = `Bot status: ${statusText}`;
    }
    if (customStatusLabel) {
        customStatusLabel.textContent = statusText;
    }

    // 2. Synchronize all dropdown option cards in #customBotMenu
    const customMenu = document.getElementById('customBotMenu');
    if (customMenu) {
        const activeBotId = (botId !== undefined && botId !== null)
            ? botId.toString()
            : ((CONFIG && CONFIG.botId) ? CONFIG.botId.toString() : null);

        customMenu.querySelectorAll('.custom-bot-option').forEach(opt => {
            if (opt.classList.contains('disabled')) return; // Leave permanently disabled bots intact

            const optId = opt.getAttribute('data-client-id');
            const isThisBotSelected = activeBotId !== null && optId === activeBotId;

            if (isThisBotSelected) {
                opt.setAttribute('data-bot-status', resolvedStatus);
            }

            // Preserve each non-selected bot's own status (offline/paused/active);
            // only a true fleet-wide pause overrides other bots to PAUSED.
            const cardBaseStatus = (opt.getAttribute('data-bot-status') || 'active').toLowerCase();
            let optStatus = isThisBotSelected ? resolvedStatus : cardBaseStatus;
            if (!isThisBotSelected && isFleetPaused && optStatus !== 'disabled' && optStatus !== 'offline') {
                optStatus = 'paused';
            }

            const optIsMuted = optStatus === 'disabled' || optStatus === 'offline';
            const optIsPaused = optStatus === 'paused' || (isFleetPaused && !optIsMuted);

            const optDot = opt.querySelector('.custom-bot-option-status-dot');
            const optPill = opt.querySelector('.custom-bot-status-pill');
            const optLabel = opt.querySelector('.custom-bot-status-label');

            const optClass = optIsMuted ? optStatus : (optIsPaused ? 'paused' : 'active');
            const optDotClass = optIsMuted ? 'disabled' : (optIsPaused ? 'paused' : 'active');
            const optText = optStatus.toUpperCase();
            const optTitle = optStatus === 'disabled'
                ? 'Bot is disabled'
                : (optStatus === 'offline'
                    ? 'Bot is offline (no recent heartbeat)'
                    : (optIsPaused ? 'Bot is paused (trading suspended)' : 'Bot is active and trading'));

            if (optDot) {
                optDot.className = `custom-bot-option-status-dot ${optDotClass}`;
                optDot.title = optTitle;
            }
            if (optPill) {
                optPill.className = `custom-bot-status-pill ${optClass}`;
                optPill.title = optTitle;
            }
            if (optLabel) {
                optLabel.textContent = optText;
            }
        });
    }
}

/**
 * Switch bot selection from custom dropdown
 * @param {Object} bot - Bot configuration object
 */
function selectCustomBot(bot) {
    closeCustomBotMenu();
    const isFleetPaused = localStorage.getItem('fleetPaused') === 'true';
    const isPaused = bot.paused === true || bot.status === 'paused' || (bot.is_trading === false) || isFleetPaused;
    if (CONFIG) {
        CONFIG.isPaused = isPaused;
    }
    syncBotStatusUI(bot.client_id, !isPaused, isFleetPaused, bot.status);
    updatePerBotControls(bot);
    const selector = document.getElementById('botSelector');
    if (selector) {
        const needsChange = selector.value !== bot.client_id.toString() || (CONFIG && CONFIG.botId !== bot.client_id);
        selector.value = bot.client_id;
        if (needsChange) {
            handleBotSelectorChange({ target: selector });
        }
    }
}

// =============================================================================
// SECTION & TABLE SWITCH LOADING INDICATOR SYSTEM
// =============================================================================

let activeSwitchToken = 0;
const pendingSwitchSections = new Set();

const BOT_SECTION_CONFIG = {
    chart: {
        badgeId: 'switchBadge-chart',
        tileId: 'tileChart',
        label: 'chart'
    },
    performance: {
        badgeId: 'switchBadge-performance',
        tileId: 'tilePerformance',
        label: 'metrics'
    },
    position: {
        badgeId: 'switchBadge-position',
        tileId: 'tilePosition',
        label: 'position'
    },
    health: {
        badgeId: 'switchBadge-health',
        tileId: 'tileHealth',
        label: 'telemetry'
    },
    strategy: {
        badgeId: 'switchBadge-strategy',
        tileId: 'tileStrategy',
        label: 'signals'
    },
    orders: {
        badgeId: 'switchBadge-orders',
        tileId: 'tileOrders',
        label: 'orders'
    },
    params: {
        badgeId: 'switchBadge-params',
        tileId: 'botParamsSection',
        label: 'parameters'
    },
    tradeHistory: {
        badgeId: 'switchBadge-tradeHistory',
        tileId: 'tileTradeHistory',
        label: 'trades'
    },
    logs: {
        badgeId: 'switchBadge-logs',
        tileId: 'tileLogs',
        label: 'logs'
    }
};

/**
 * Begin bot switch loading state across dashboard sections
 * Mentions that underlying data is loading due to change in bot/symbol
 * @param {string} symbol - Target symbol being switched to
 */
function beginBotSwitchLoading(symbol) {
    const sym = (symbol || CONFIG?.symbol || 'bot').toUpperCase();
    activeSwitchToken++;
    const currentToken = activeSwitchToken;
    pendingSwitchSections.clear();

    // 1. Header status pill
    const globalStatus = document.getElementById('botSwitchStatusPill');
    const globalText = document.getElementById('botSwitchStatusText');
    if (globalStatus) {
        globalStatus.style.display = 'inline-flex';
        globalStatus.style.opacity = '1';
        globalStatus.className = 'bot-switch-status-pill loading';
        if (globalText) {
            globalText.textContent = `Switching to ${sym}...`;
        }
    }

    // 2. Mark each section as loading with explicit badge mentioning bot change
    Object.keys(BOT_SECTION_CONFIG).forEach(secKey => {
        pendingSwitchSections.add(secKey);
        setSectionLoadingIndicator(secKey, true, sym);
    });

    // 3. Set table and content placeholders
    setTableLoadingPlaceholders(sym);

    // 4. Safety timeout to prevent any indicator from staying stuck indefinitely
    setTimeout(() => {
        if (activeSwitchToken === currentToken && pendingSwitchSections.size > 0) {
            pendingSwitchSections.forEach(secKey => {
                completeSectionSwitchLoading(secKey, true);
            });
        }
    }, 15000);

    return currentToken;
}

/**
 * Set section-level loading indicator badge and tile styling
 */
function setSectionLoadingIndicator(secKey, isLoading, symbol, isError = false) {
    const cfg = BOT_SECTION_CONFIG[secKey];
    if (!cfg) return;

    const badge = document.getElementById(cfg.badgeId);
    const tile = cfg.tileId ? document.getElementById(cfg.tileId) : null;
    const sym = (symbol || CONFIG?.symbol || 'bot').toUpperCase();

    if (isLoading) {
        if (tile) tile.classList.add('tile-bot-switching');
        if (badge) {
            badge.style.display = 'inline-flex';
            badge.style.opacity = '1';
            badge.className = 'section-switch-badge loading';
            badge.innerHTML = `<span class="badge-spinner"></span> <span class="badge-text">Switching bot: loading ${sym} ${cfg.label}...</span>`;
        }
    } else {
        if (tile) tile.classList.remove('tile-bot-switching');
        if (badge) {
            if (isError) {
                badge.className = 'section-switch-badge error';
                badge.innerHTML = `<span class="badge-icon">⚠️</span> <span class="badge-text">Failed loading ${sym} ${cfg.label}</span>`;
                setTimeout(() => {
                    if (badge.classList.contains('error')) {
                        badge.style.display = 'none';
                    }
                }, 4000);
            } else {
                badge.className = 'section-switch-badge updated';
                badge.innerHTML = `<span class="badge-icon">✓</span> <span class="badge-text">${sym} ${cfg.label} updated</span>`;
                setTimeout(() => {
                    if (badge.classList.contains('updated')) {
                        badge.style.opacity = '0';
                        setTimeout(() => {
                            badge.style.display = 'none';
                            badge.style.opacity = '1';
                        }, 300);
                    }
                }, 1800);
            }
        }
    }
}

/**
 * Mark a section as completed after its network fetch/render completes
 */
function completeSectionSwitchLoading(secKey, isError = false) {
    if (!pendingSwitchSections.has(secKey)) return;
    pendingSwitchSections.delete(secKey);
    setSectionLoadingIndicator(secKey, false, CONFIG?.symbol, isError);

    // Hide chart overlay if chart section finished
    if (secKey === 'chart') {
        const chartOverlay = document.getElementById('chartSwitchOverlay');
        if (chartOverlay) {
            chartOverlay.style.opacity = '0';
            setTimeout(() => {
                chartOverlay.style.display = 'none';
                chartOverlay.style.opacity = '1';
            }, 250);
        }
    }

    // Clean up loading placeholders inside tables & containers if still showing placeholder
    if (secKey === 'orders') {
        const ordersTbody = document.getElementById('positionOrdersTableBody');
        if (ordersTbody && ordersTbody.querySelector('.table-switch-loading')) {
            ordersTbody.innerHTML = isError
                ? `<tr><td colspan="8" style="text-align: center; padding: 20px; color: #f56565;">⚠️ Unable to load ${CONFIG?.symbol || ''} positions &amp; orders</td></tr>`
                : '<tr><td colspan="8" style="text-align: center; padding: 20px; color: #a0aec0;">No active position</td></tr>';
            ordersTbody.dataset.lastContent = isError ? '' : JSON.stringify({ hasPosition: false });
        }
        const ordersStatus = document.getElementById('positionOrdersStatus');
        if (ordersStatus && ordersStatus.textContent && ordersStatus.textContent.startsWith('Loading')) {
            ordersStatus.textContent = isError ? 'Error loading orders' : 'No active position';
        }
    }

    if (secKey === 'tradeHistory') {
        const tradeTbody = document.getElementById('tradeHistoryBody');
        if (tradeTbody && tradeTbody.querySelector('.table-switch-loading')) {
            tradeTbody.innerHTML = isError
                ? `<tr><td colspan="15" style="text-align: center; padding: 20px; color: #f56565;">⚠️ Unable to load ${CONFIG?.symbol || ''} trade history</td></tr>`
                : '<tr><td colspan="15" style="text-align: center; padding: 20px; color: #a0aec0;">No trade history found</td></tr>';
        }
        const tradeCount = document.getElementById('tradeCount');
        if (tradeCount && tradeCount.textContent && tradeCount.textContent.startsWith('Loading')) {
            tradeCount.textContent = isError ? 'Error loading trades' : '0 trades';
        }
    }

    if (secKey === 'logs') {
        const logsContainer = document.getElementById('logsContainer');
        if (logsContainer && logsContainer.querySelector('.logs-switch-placeholder')) {
            logsContainer.innerHTML = isError
                ? `<div style="text-align: center; padding: 20px; color: #f56565;">⚠️ Unable to load ${CONFIG?.symbol || ''} logs</div>`
                : '<div style="text-align: center; padding: 20px; color: #a0aec0;">No logs recorded yet</div>';
            logsContainer.dataset.lastContent = '';
        }
    }

    if (secKey === 'params') {
        const paramsGrid = document.getElementById('paramsCardsGrid');
        if (paramsGrid && paramsGrid.querySelector('.params-loading-placeholder')) {
            paramsGrid.innerHTML = isError
                ? `<div class="params-loading-placeholder" style="color: #f56565;">⚠️ Unable to load ${CONFIG?.symbol || ''} parameters</div>`
                : '<div class="params-loading-placeholder" style="color: #a0aec0;">No parameters configured</div>';
        }
    }

    // When all sections finish, update the global header status pill
    if (pendingSwitchSections.size === 0) {
        const globalStatus = document.getElementById('botSwitchStatusPill');
        const globalText = document.getElementById('botSwitchStatusText');
        if (globalStatus) {
            globalStatus.className = 'bot-switch-status-pill updated';
            if (globalText) {
                globalText.textContent = `✓ Switched to ${CONFIG.symbol}`;
            }
            setTimeout(() => {
                if (globalStatus.classList.contains('updated')) {
                    globalStatus.style.opacity = '0';
                    setTimeout(() => {
                        globalStatus.style.display = 'none';
                        globalStatus.style.opacity = '1';
                    }, 400);
                }
            }, 2200);
        }
    }
}

/**
 * Set loading placeholders inside tables, containers, and overlays during bot switch
 */
function setTableLoadingPlaceholders(symbol) {
    const sym = (symbol || CONFIG?.symbol || 'bot').toUpperCase();

    // 1. Orders table
    const ordersTbody = document.getElementById('positionOrdersTableBody');
    const ordersStatus = document.getElementById('positionOrdersStatus');
    if (ordersTbody) {
        ordersTbody.dataset.lastContent = '';
        ordersTbody.innerHTML = `
            <tr>
                <td colspan="8" class="table-switch-loading">
                    <div class="table-switch-spinner-wrap">
                        <span class="section-switch-spinner"></span>
                        <div class="table-switch-text">Switching bot to <strong class="switch-symbol-hl">${sym}</strong> &mdash; loading active positions &amp; orders...</div>
                        <div class="table-switch-subtext">Fetching broker positions and order book for ${sym} due to bot change</div>
                    </div>
                </td>
            </tr>
        `;
    }
    if (ordersStatus) {
        ordersStatus.textContent = `Loading ${sym} orders...`;
    }

    // 2. Trade History table
    const tradeTbody = document.getElementById('tradeHistoryBody');
    const tradeCount = document.getElementById('tradeCount');
    if (tradeTbody) {
        tradeTbody.innerHTML = `
            <tr>
                <td colspan="15" class="table-switch-loading">
                    <div class="table-switch-spinner-wrap">
                        <span class="section-switch-spinner"></span>
                        <div class="table-switch-text">Switching bot to <strong class="switch-symbol-hl">${sym}</strong> &mdash; loading trade history...</div>
                        <div class="table-switch-subtext">Fetching executed trades and P&amp;L records for ${sym} due to bot change</div>
                    </div>
                </td>
            </tr>
        `;
    }
    if (tradeCount) {
        tradeCount.textContent = `Loading ${sym} trades...`;
    }

    // 3. Alerts & Logs container
    const logsContainer = document.getElementById('logsContainer');
    if (logsContainer) {
        logsContainer.dataset.lastContent = '';
        logsContainer.innerHTML = `
            <div class="logs-switch-placeholder">
                <div class="table-switch-spinner-wrap">
                    <span class="section-switch-spinner"></span>
                    <div class="table-switch-text">Switching bot to <strong class="switch-symbol-hl">${sym}</strong> &mdash; loading logs...</div>
                    <div class="table-switch-subtext">Filtering activity events and engine logs for ${sym} due to bot change</div>
                </div>
            </div>
        `;
    }

    // 4. Strategy Parameters
    const paramsGrid = document.getElementById('paramsCardsGrid');
    const paramDesc = document.getElementById('paramBotDesc');
    if (paramsGrid) {
        paramsGrid.innerHTML = `
            <div class="params-loading-placeholder">
                <span class="params-spinner"></span> Switching bot to <strong class="switch-symbol-hl">${sym}</strong> &mdash; loading active parameters...
            </div>
        `;
    }
    if (paramDesc) {
        paramDesc.textContent = `Switching bot to ${sym} — loading configuration parameters...`;
    }

    // 5. Price chart overlay
    const chartOverlay = document.getElementById('chartSwitchOverlay');
    if (chartOverlay) {
        const overlayText = chartOverlay.querySelector('.chart-switch-overlay-text');
        if (overlayText) {
            overlayText.innerHTML = `Switching bot to <strong class="switch-symbol-hl">${sym}</strong> &mdash; loading price chart...`;
        }
        chartOverlay.style.display = 'flex';
        chartOverlay.style.opacity = '1';
    }

    // 6. Current position status
    const posStatus = document.getElementById('positionStatus');
    if (posStatus) {
        posStatus.textContent = `Loading ${sym}...`;
    }
}

/**
 * Handle bot selector change event
 * Reloads dashboard with selected bot's data
 */
async function handleBotSelectorChange(event) {
    const selectedBotId = parseInt(event.target.value);

    // Validate input
    if (isNaN(selectedBotId) || selectedBotId < 1) {
        Logger.error('BotFocus', 'Invalid bot ID selected', event.target.value);
        showError('Invalid Selection', 'Please select a valid bot');
        return;
    }

    // Resolve target symbol early from selector options if possible
    let targetSymbol = '';
    const selector = event.target;
    if (selector && selector.options) {
        for (let i = 0; i < selector.options.length; i++) {
            if (parseInt(selector.options[i].value) === selectedBotId) {
                const text = selector.options[i].textContent || '';
                const match = text.match(/^([A-Za-z0-9]+)/);
                if (match) targetSymbol = match[1].toUpperCase();
                break;
            }
        }
    }

    Logger.info('BotFocus', `Bot selector changed to client_id: ${selectedBotId} (${targetSymbol})`);

    // Stop all update timers to prevent race conditions
    stopAllTimers();

    // Trigger loading indicators across all tables and sections immediately!
    beginBotSwitchLoading(targetSymbol);

    try {
        // Save preference
        localStorage.setItem('selectedBotId', selectedBotId.toString());

        // Reload configuration (will pick up the saved preference)
        const success = await loadBotConfig();

        if (success) {
            // Clear cached content so debounce guards don't suppress the fresh data
            document.querySelectorAll('[data-last-content]').forEach(el => {
                delete el.dataset.lastContent;
            });

            // Reset timestamps so table/log throttles don't block the first fetch
            lastUpdateTimestamps.positions = 0;
            lastUpdateTimestamps.orders = 0;
            lastUpdateTimestamps.logs = 0;

            // Immediate refresh of all sections for the new bot
            await fetchInitialData();

            // Restart periodic timers (fetchInitialData above already did the first fetch)
            startPeriodicTimers();
            showNotification(`Switched to ${CONFIG.symbol} bot`, 'success');
        } else {
            Object.keys(BOT_SECTION_CONFIG).forEach(secKey => completeSectionSwitchLoading(secKey, true));
            showError('Failed to switch bot', 'Could not load bot configuration');
        }
    } catch (error) {
        Object.keys(BOT_SECTION_CONFIG).forEach(secKey => completeSectionSwitchLoading(secKey, true));
        Logger.error('BotFocus', 'Error switching bots', error);
        showError('Error', 'Failed to switch bots');
    }
}

/**
 * Use fallback configuration
 * Attempts to load from localStorage cache, otherwise uses safe defaults
 */
function useFallbackConfig() {
    // Try to load last good config from cache
    try {
        const cached = localStorage.getItem('lastGoodConfig');
        if (cached) {
            const cachedConfig = JSON.parse(cached);
            const age = Date.now() - cachedConfig.timestamp;

            // Use cache if less than 24 hours old
            if (age < 86400000) {
                Logger.info('BotFocus', 'Using cached config from localStorage', cachedConfig);
                CONFIG = {
                    ...DEFAULT_CONFIG,
                    symbol: cachedConfig.symbol,
                    botName: cachedConfig.botName,
                    botId: cachedConfig.botId
                };
                configReady = false; // Mark as not ready (using stale cache)
                updateSymbolReferences();
                return;
            }
        }
    } catch (e) {
        Logger.warn('BotFocus', 'Failed to load cached config', e);
    }

    // Fall back to error indicator
    CONFIG = {
        ...DEFAULT_CONFIG,
        symbol: '⚠️ CONFIG ERROR',
        botName: 'unknown',
        botId: 1
    };
    configReady = false;

    Logger.warn('BotFocus', 'Using fallback configuration with error indicator', CONFIG);
    updateSymbolReferences();
}

/**
 * Update all symbol references in the page
 * Called after config is loaded to populate dynamic elements
 */
function updateSymbolReferences() {
    if (!CONFIG) return;

    // Cache DOM elements on first call (performance optimization)
    if (!ELEMENTS.pageTitle) {
        ELEMENTS.pageTitle = document.getElementById('pageTitle');
        ELEMENTS.chartSymbol = document.getElementById('chartSymbol');
        ELEMENTS.symbolPlaceholders = Array.from(document.querySelectorAll('.symbol-placeholder'));
    }

    // Update page title
    document.title = `${CONFIG.symbol} Focus - SMA Bot Dashboard`;

    // Update header
    if (ELEMENTS.pageTitle) {
        ELEMENTS.pageTitle.textContent = `${CONFIG.symbol} Focus Dashboard`;
    }

    // Update chart title
    if (ELEMENTS.chartSymbol) {
        ELEMENTS.chartSymbol.textContent = CONFIG.symbol;
    }

    // Update all elements with class 'symbol-placeholder'
    ELEMENTS.symbolPlaceholders.forEach(el => {
        el.textContent = CONFIG.symbol;
    });

    // Update custom bot trigger pill and title
    const customPill = document.getElementById('customBotPill');
    const customTitle = document.getElementById('customBotTitle');
    const botStrategy = document.getElementById('botStrategy');

    if (customPill) {
        customPill.textContent = CONFIG.symbol;
        if (CONFIG.symbol === 'NVDA') {
            customPill.classList.add('nvda');
        } else {
            customPill.classList.remove('nvda');
        }
    }

    if (customTitle) {
        customTitle.textContent = CONFIG.botName || `${CONFIG.symbol.toLowerCase()}_sma`;
    }

    if (botStrategy && CONFIG.strategy) {
        botStrategy.textContent = CONFIG.strategy === 'sma_crossover' ? 'SMA 5/20 Crossover' : CONFIG.strategy;
    }

    // Update header trigger status dot and mode pill
    const customModePill = document.getElementById('customBotModePill');
    const botMode = (CONFIG.profile || CONFIG.trading_mode || CONFIG.tradingProfile || _profileCache.value || 'paper').toLowerCase();

    const isFleetPaused = localStorage.getItem('fleetPaused') === 'true';
    const isBotActive = !CONFIG.isPaused && !isFleetPaused;
    syncBotStatusUI(CONFIG.botId, isBotActive, isFleetPaused, CONFIG.status);

    if (customModePill) {
        customModePill.className = `custom-bot-mode-pill ${botMode}`;
        customModePill.textContent = botMode.toUpperCase();
    }

    const portEl = document.getElementById('tradingPort');
    if (portEl) {
        const isLive = (botMode === 'live');
        portEl.textContent = isLive ? '4001 (Live)' : '4002 (Gateway)';
    }

    // Update selected state in custom dropdown menu
    document.querySelectorAll('.custom-bot-option').forEach(opt => {
        const clientId = parseInt(opt.getAttribute('data-client-id'));
        if (clientId === CONFIG.botId) {
            opt.classList.add('selected');
            opt.setAttribute('aria-selected', 'true');
        } else {
            opt.classList.remove('selected');
            opt.setAttribute('aria-selected', 'false');
        }
    });

    // Load bot configuration parameters for active symbol
    loadBotParameters(CONFIG.symbol);

    // Refresh pending switch badge texts with confirmed symbol
    if (pendingSwitchSections.size > 0) {
        pendingSwitchSections.forEach(secKey => {
            setSectionLoadingIndicator(secKey, true, CONFIG.symbol);
        });
        const globalText = document.getElementById('botSwitchStatusText');
        if (globalText) globalText.textContent = `Switching to ${CONFIG.symbol}...`;
    }

    Logger.debug('Updated symbol references to:', CONFIG.symbol);
}

// Active Bot Parameters State
let currentBotParams = null;
let currentParamCategory = 'all';

/**
 * Fetch and render bot configuration parameters for the specified symbol
 * @param {string} symbol - Ticker symbol (e.g. 'IWM', 'NVDA')
 */
async function loadBotParameters(symbol) {
    if (!symbol) return;
    const badgeEl = document.getElementById('paramSymbolBadge');
    const descEl = document.getElementById('paramBotDesc');
    const gridEl = document.getElementById('paramsCardsGrid');

    if (badgeEl) {
        badgeEl.textContent = symbol.toUpperCase();
        if (symbol.toUpperCase() === 'NVDA') {
            badgeEl.classList.add('nvda');
        } else {
            badgeEl.classList.remove('nvda');
        }
    }

    try {
        const endpoint = (typeof API_ENDPOINTS !== 'undefined' && API_ENDPOINTS.BOT_PARAMS) 
            ? API_ENDPOINTS.BOT_PARAMS(symbol) 
            : `/api/bot-params/${symbol}`;

        const res = await fetch(endpoint, {
            credentials: 'include'
        });

        if (res.status === 401) {
            handleSessionExpired();
            return;
        }

        if (!res.ok) {
            throw new Error(`HTTP ${res.status}: ${res.statusText}`);
        }
        const data = await res.json();
        const params = data.parameters || data;
        currentBotParams = params;

        if (descEl) {
            descEl.textContent = params.description || `${symbol.toUpperCase()} configuration parameters`;
        }

        renderBotParameters(params);
        completeSectionSwitchLoading('params');
    } catch (err) {
        completeSectionSwitchLoading('params', true);
        Logger.error('BotFocus', `Failed to load bot parameters for ${symbol}`, err);
        if (gridEl) {
            gridEl.innerHTML = `
                <div class="params-loading-placeholder" style="color: #f56565;">
                    <span>⚠️</span> Unable to load parameters for ${symbol}: ${err.message}
                </div>
            `;
        }
    }
}

/**
 * Format helpers for parameter display
 */
function fmtParamCurrency(num) {
    if (num === undefined || num === null) return '--';
    return `$${Number(num).toLocaleString('en-US', { minimumFractionDigits: 0, maximumFractionDigits: 2 })}`;
}

function fmtParamPercent(num, plus = false) {
    if (num === undefined || num === null) return '--';
    const val = Number(num) * 100;
    const sign = plus && val > 0 ? '+' : '';
    return `${sign}${val.toFixed(2)}%`;
}

function fmtParamPill(bool, trueText = 'ENABLED', falseText = 'DISABLED') {
    const isTrue = Boolean(bool);
    return `<span class="param-pill ${isTrue ? 'enabled' : 'disabled'}">${isTrue ? trueText : falseText}</span>`;
}

/**
 * Render bot parameter domain cards
 * @param {Object} params - The parsed bot parameters JSON
 */
function renderBotParameters(params) {
    const gridEl = document.getElementById('paramsCardsGrid');
    if (!gridEl || !params) return;
    const formatBand = (value) => value === undefined || value === null
        ? '<span class="param-pill tag">inherit base</span>'
        : `<span class="param-val number">${Number(value).toFixed(2)}</span>`;

    const cards = [
        // 1. Capital Allocation & Sizing
        {
            category: 'capital',
            icon: '💰',
            title: 'Capital & Position Sizing',
            desc: 'Portfolio bucket sizing, risk allocation, and derived capital invariants',
            rows: [
                { key: 'Long Bucket Capital (fleet weight)', val: `<span class="param-val number highlight-green">${fmtParamCurrency(params.capital?.capital_per_bucket_long ?? 30000)}</span> <small style="font-size:10px;opacity:.7;">scaled by fleet factor</small>` },
                { key: 'Short Bucket Capital (fleet weight)', val: `<span class="param-val number">${fmtParamCurrency(params.capital?.capital_per_bucket_short ?? 1000)}</span> <small style="font-size:10px;opacity:.7;">scaled by fleet factor</small>` },
                // No Max Position Capital row: the knob was removed entirely
                // (2026-12-29) — size is bounded by slice/cash/fleet gates.
                { key: 'Min Position Shares', val: (() => {
                    const shares = params.atr_parameters?.position_min_shares ?? (params.covered_calls?.use_covered_calls ? 100 : 1);
                    return `<span class="param-val number">${shares} shares <small style="font-size:10px;opacity:.7;">(auto-derived)</small></span>`;
                })() },
                { key: 'Sizing Method', val: (() => {
                    // Dynamic fleet sizing is profile-level (0.95 in both
                    // profiles); a bot-level override, when present in
                    // params, wins. Absent that, sizing follows the profile.
                    const util = params.capital?.dynamic_capital_utilization ?? params.dynamic_capital_utilization;
                    return (typeof util === 'number' && util > 0)
                        ? `<span class="param-pill tag highlight-green">Dynamic Fleet Slice (${Math.round(util * 100)}% of NetLiq)</span>`
                        : '<span class="param-pill tag highlight-green">Bucket Capital (profile-sized)</span>';
                })() },
                { key: 'Risk Scale Multiplier', val: `<span class="param-val number highlight-blue">${Number(params.risk_scale ?? 1.0).toFixed(2)}x</span>` }
            ]
        },
        // 2. Risk Management & Stops
        {
            category: 'risk',
            icon: '🛑',
            title: 'Risk Management & Stops',
            desc: 'Hard stop floors, net profit target, and trailing ATR stop triggers',
            rows: [
                { key: 'Hard Stop Loss Floor', val: `<span class="param-val number highlight-purple">${fmtParamPercent(1 - (params.risk_management?.stop_loss_threshold ?? 0.95), false)} (${params.risk_management?.stop_loss_threshold ?? 0.95}x)</span>` },
                { key: 'Net Profit Target', val: `<span class="param-val number highlight-green">${fmtParamPercent(params.risk_management?.profit_target_net ?? 0.015, true)}</span>` },
                { key: 'ATR Stop Multiplier', val: `<span class="param-val number">${params.exit_logic?.atr_stop_multiplier ?? params.atr_parameters?.atr_stop_multiplier ?? 2.0}x ATR (L0 Invariant Base)</span>` },
                { key: 'Trailing Stop % (fallback only)', val: `<span class="param-val number">${fmtParamPercent(params.atr_parameters?.trailing_stop_pct ?? 0.03)}</span>` },
                { key: 'Activation Floor %', val: `<span class="param-val number">${fmtParamPercent(params.atr_parameters?.activation_floor_pct ?? 0.012)}</span>` },
                { key: 'Trailing Stop ATR', val: `<span class="param-val number">${params.atr_parameters?.trailing_stop_atr_multiplier ?? 2.0}x ATR</span>` },
                { key: 'Activation Floor ATR', val: `<span class="param-val number">${params.atr_parameters?.activation_floor_atr_multiplier ?? 1.5}x ATR</span>` },
                { key: 'Max ATR Ratio Trailing', val: `<span class="param-val number">${params.atr_parameters?.max_atr_ratio_for_trailing ?? 2.0}x</span>` }
            ]
        },
        // 3. Entry Filters & Timing
        {
            category: 'entry',
            icon: '🎯',
            title: 'Entry Filters & Timing',
            desc: 'Crossover tick confirmation and signal expiry',
            rows: [
                { key: 'Confirmation Ticks', val: `<span class="param-val number">${params.strategy_params?.confirmation_ticks_required ?? params.entry_filters?.confirmation_ticks_required ?? 0} ticks</span>` },
                { key: 'Min Confirmation Time', val: `<span class="param-val number">${params.strategy_params?.confirmation_min_seconds ?? params.entry_filters?.confirmation_min_seconds ?? 20} sec</span>` },
                { key: 'Confirmation Mode', val: `<span class="param-pill tag">${params.strategy_params?.confirmation_mode ?? params.entry_filters?.confirmation_mode ?? 'atr_max_floor'}</span>` },
                { key: 'Min % Price Floor', val: `<span class="param-val number">${fmtParamPercent(params.strategy_params?.confirmation_min_pct_floor ?? params.entry_filters?.confirmation_min_pct_floor ?? 0.001)}</span>` },
                { key: 'Confirmation ATR Mult', val: `<span class="param-val number">${params.strategy_params?.confirmation_atr_multiplier ?? params.entry_filters?.confirmation_atr_multiplier ?? 0.25}x ATR</span>` },
                { key: 'Crossover Expiry', val: `<span class="param-val number">${params.strategy_params?.crossover_expiration_seconds ?? params.entry_filters?.crossover_expiration_seconds ?? 3600} sec</span>` }
            ]
        },
        // 4. Shadow opportunity entry quality; risk/sizing remains allocator-owned.
        {
            category: 'opportunity',
            icon: '🧭',
            title: 'Opportunity Entry Quality',
            desc: 'Shadow candidate thresholds; adaptive bands inherit the configured base unless explicitly set',
            rows: [
                { key: 'Opportunity Mode', val: `<span class="param-pill tag">${params.opportunity_engine?.opportunity_mode ?? 'off'}</span>` },
                { key: 'Base Min Confidence', val: `<span class="param-val number">${Number(params.opportunity_engine?.opportunity_min_confidence ?? 0).toFixed(2)}</span>` },
                { key: 'Base RVOL Floor', val: `<span class="param-val number">${Number(params.opportunity_engine?.opportunity_rvol_floor ?? 0.6).toFixed(2)}</span>` },
                { key: 'Base ADX Soft Floor', val: `<span class="param-val number">${Number(params.opportunity_engine?.opportunity_adx_soft_floor ?? 15).toFixed(1)}</span>` },
                { key: 'Base Breakout ATR Mult', val: `<span class="param-val number">${Number(params.opportunity_engine?.opportunity_breakout_atr_mult ?? 0.25).toFixed(2)}</span>` },
                { key: 'Relaxed Confidence / RVOL', val: `${formatBand(params.adaptive_entry?.relaxed_min_confidence)} / ${formatBand(params.adaptive_entry?.relaxed_rvol_floor)}` },
                { key: 'Strict Confidence / RVOL', val: `${formatBand(params.adaptive_entry?.strict_min_confidence)} / ${formatBand(params.adaptive_entry?.strict_rvol_floor)}` },
                { key: 'Relaxed ADX / Breakout ATR', val: `${formatBand(params.adaptive_entry?.relaxed_adx_soft_floor)} / ${formatBand(params.adaptive_entry?.relaxed_breakout_atr_mult)}` },
                { key: 'Strict ADX / Breakout ATR', val: `${formatBand(params.adaptive_entry?.strict_adx_soft_floor)} / ${formatBand(params.adaptive_entry?.strict_breakout_atr_mult)}` }
            ]
        },
        // 5. Covered Calls Overlay
        {
            category: 'calls',
            icon: '📜',
            title: 'Covered Calls Overlay',
            desc: 'Options income overlay rules, dual-mode governance, strike offsets, and expiry cadence',
            rows: [
                { key: 'Covered Calls Strategy', val: fmtParamPill(params.covered_calls?.use_covered_calls) },
                // --- Dual-Mode Governance (cc_mode, #199 visibility) ---
                { key: 'Strategy Mode', val: (() => {
                    const mode = params.covered_calls?.cc_mode ?? 'TOTAL_RETURN';
                    const cls = mode === 'INCOME' ? 'highlight-green' : 'highlight-blue';
                    return `<span class="param-pill tag ${cls}">${mode}</span>`;
                })() },
                { key: 'Call Eligibility', val: '<span class="param-pill tag">Runtime (regime × vol/IV × cc_mode)</span>' },
                { key: 'Strike / Tenor / Premium', val: '<span class="param-val number">Runtime-derived (no user CC knobs)</span>' },
                { key: 'Assignment Intent', val: '<span class="param-pill tag highlight-green">Assignment-tolerant / hold to expiry</span>' },
                { key: 'Defensive Roll', val: '<span class="param-pill tag" style="opacity:.8">Disabled by default (non-aggressive)</span>' },
                { key: 'Profit Target Buyback', val: '<span class="param-val number" style="opacity:.8">Off by default (discretionary)</span>' }
            ]
        },
        // 6. Regime & Macro Trend
        {
            category: 'regime',
            icon: '🧭',
            title: 'Regime & Macro Trend',
            desc: 'ADX directional momentum, SMA 200 anchor, and neutral entry behavior',
            rows: [
                { key: 'Regime Filter', val: fmtParamPill(params.regime?.use_regime_filter) },
                { key: 'ADX Period', val: `<span class="param-val number">${params.regime?.adx_period ?? 14} bars</span>` },
                { key: 'ADX Trend Threshold', val: `<span class="param-val number highlight-green">${params.regime?.adx_trend_threshold ?? 22.0}</span>` },
                { key: 'ADX Exit Threshold', val: `<span class="param-val number highlight-purple">${params.regime?.adx_exit_threshold ?? 18.0}</span>` },
                { key: 'Min DI Spread (+/-)', val: `<span class="param-val number">${params.regime?.di_spread_min ?? 3.0} pts</span>` },
                { key: 'SMA 200 Macro Anchor', val: fmtParamPill(params.regime?.adx_regime_sma200_anchor, 'ACTIVE (Bull/Bear)', 'DISABLED') },
                { key: 'Neutral Entry Gate', val: '<span class="param-pill tag">Runtime (indicators)</span>' },
                { key: 'Neutral Entry Mode', val: `<span class="param-pill tag">${params.neutral_regime?.neutral_entry_mode ?? 'aggressive'}</span>` }
            ]
        },
        // 7. Adaptive PnL & Scaling
        {
            category: 'adaptive',
            icon: '⚡',
            title: 'Adaptive PnL & Scaling',
            desc: 'Dynamic profit locking, giveback protection, and scaling',
            rows: [
                { key: 'Adaptive PnL Engine', val: fmtParamPill(params.adaptive_pnl?.enable_adaptive_pnl) },
                { key: 'Break-Even Stop Lock', val: `<span class="param-val number highlight-blue">${params.adaptive_pnl?.break_even_lock_r_multiple ?? 1.0}R Multiple (hourly ATR)</span>` },
                { key: 'Scale-Out Target', val: `<span class="param-val number">${params.adaptive_pnl?.scale_out_target_r ?? 1.5}R hourly ATR (Take ${fmtParamPercent(params.adaptive_pnl?.scale_out_pct ?? 0.5)})</span>` },
                { key: 'Pyramiding on Trend', val: fmtParamPill(params.adaptive_pnl?.enable_pyramiding, `TRIG ${params.adaptive_pnl?.pyramid_trigger_r_multiple ?? 1.2}R hourly ATR (+${fmtParamPercent(params.adaptive_pnl?.pyramid_add_pct ?? 0.5)})`, 'DISABLED') },
                { key: 'Peak Giveback Shield', val: fmtParamPill(params.adaptive_pnl?.peak_giveback_shield_enabled, `@ ${params.adaptive_pnl?.peak_giveback_min_r ?? 2.0}R hourly ATR (LOCK ${fmtParamPercent(params.adaptive_pnl?.peak_giveback_protect_pct ?? 0.75)})`, 'DISABLED') },
                { key: 'Re-Entry Suppression', val: fmtParamPill(params.adaptive_pnl?.re_entry_suppression_enabled, `${params.adaptive_pnl?.re_entry_cooldown_bars ?? 4} BARS COOLDOWN`, 'DISABLED') },
                { key: 'Time Decay Stop', val: fmtParamPill(params.adaptive_pnl?.time_decay_enabled, `${params.adaptive_pnl?.time_decay_max_days ?? 10}d`, 'DISABLED') },
                { key: 'Learned Regimes (Effective)', val: (() => {
                    const eff = params.adaptive_pnl?.effective_thresholds;
                    if (!eff || typeof eff !== 'object' || Object.keys(eff).length === 0) {
                        return '<span class="param-pill tag">Baseline Scalars Active</span>';
                    }
                    const summary = [];
                    for (const [attr, regMap] of Object.entries(eff)) {
                        if (regMap && typeof regMap === 'object' && Object.keys(regMap).length > 0) {
                            const shortAttr = attr.replace('_r_multiple', '').replace('_target_r', '').replace('_min_r', '').replace('max_days', 'days');
                            for (const [reg, val] of Object.entries(regMap)) {
                                summary.push(`${shortAttr}[${reg}]: ${val}`);
                            }
                        }
                    }
                    if (summary.length === 0) return '<span class="param-pill tag">Baseline Scalars Active</span>';
                    return `<div class="param-pills-wrap">${summary.map(s => `<span class="param-pill tag highlight-blue">${escapeHtml(s)}</span>`).join('')}</div>`;
                })() }
            ]
        },
        // 8. Exits & Threshold Coordination
        {
            category: 'coordination',
            icon: '🔄',
            title: 'Exits & Threshold Coordination',
            desc: 'Coordination between stock exit thresholds, covered call triggers, and time limits',
            rows: [
                { key: 'Min Move for Call', val: `<span class="param-val number">${params.threshold_coordination?.min_move_for_call_atr ?? 1.0}x ATR / ${fmtParamPercent(params.threshold_coordination?.min_move_for_call_absolute_pct ?? 0.001)}</span>` },
                { key: 'Take Profit (With Call)', val: `<span class="param-val number highlight-green">${params.threshold_coordination?.take_profit_with_call_atr ?? 3.0}x hourly ATR / ${fmtParamPercent(params.threshold_coordination?.take_profit_absolute_pct ?? 0.005)}</span>` },
                { key: 'Take Profit (No Call)', val: `<span class="param-val number highlight-green">${params.threshold_coordination?.take_profit_without_call_atr ?? 6.0}x hourly ATR</span>` },
                // #493/B8: hold cap and slope exit are core policy derived from cc_mode.
                { key: 'Max Holding Hours', val: (() => {
                    const derived = params.covered_calls?.cc_mode === 'INCOME' ? 144 : 0;
                    const hours = params.threshold_coordination?.max_hold_hours ?? derived;
                    return `<span class="param-val number">${hours > 0 ? hours + ' hrs' : 'Indefinite (0.0)'} <span class="param-pill tag">core policy</span></span>`;
                })() },
                { key: 'SMA Slope Exit', val: fmtParamPill(params.exit_logic?.use_sma_slope_exit ?? (params.covered_calls?.cc_mode === 'INCOME'), `THRESH ${params.exit_logic?.sma_slope_threshold ?? -0.001}`, 'DISABLED') },
                { key: 'Use ATR Targets', val: fmtParamPill(params.exit_logic?.use_atr_targets) }
            ]
        },
        // 9. Security Profile & Behavior
        {
            category: 'security',
            icon: '🛡️',
            title: 'Security Profile & Behavior',
            desc: 'Asset archetype, market hours rules, earnings protection, and orchestrator',
            rows: [
                { key: 'Asset Archetype', val: `<span class="param-pill tag">${params.security_profile?.asset_archetype ?? 'EQUITY'}</span>` },
                { key: 'Extended Hours Trading', val: fmtParamPill(params.trading_behavior?.allow_extended_hours, 'ALLOWED', 'DISABLED') },
                { key: 'Short Position Entries', val: fmtParamPill(params.trading_behavior?.allow_short_entries, 'ALLOWED', 'DISABLED') },
                { key: 'Earnings Freeze', val: fmtParamPill(params.security_profile?.enable_earnings_freeze, 'ACTIVE (AUTO-FREEZE)', 'DISABLED') },
                { key: 'Ex-Dividend Shield', val: fmtParamPill(params.security_profile?.enable_ex_dividend_shield, 'ACTIVE', 'DISABLED') },
                { key: 'Strategy Intent', val: `<span class="param-pill tag">${params.orchestrator?.strategy_intent ?? 'SURFACE_ALL'}</span>` },
                { key: 'Macro Benchmark & VIX', val: `<span class="param-val highlight-blue">${params.macro_signals?.benchmark_symbol ?? 'SPY'} (VIX ${params.macro_signals?.vix_threshold_moderate ?? 15.0}/${params.macro_signals?.vix_threshold_high ?? 25.0})</span>` }
            ]
        }
    ];

    gridEl.innerHTML = cards.map(c => `
        <div class="param-card ${currentParamCategory !== 'all' && currentParamCategory !== c.category ? 'hidden-by-filter' : ''}" data-category="${c.category}">
            <div class="param-card-header">
                <div class="param-card-icon">${c.icon}</div>
                <div class="param-card-title">${c.title}</div>
            </div>
            <div class="param-card-desc">${c.desc}</div>
            <div class="param-items-list">
                ${c.rows.map(r => `
                    <div class="param-row">
                        <span class="param-key">${r.key}</span>
                        ${r.val}
                    </div>
                `).join('')}
            </div>
        </div>
    `).join('');
}

/**
 * Show error notification to user
 * Creates a dismissible toast notification with styling
 *
 * @param {string} title - Error title
 * @param {string} message - Error details
 */
function showError(title, message) {
    const errorDiv = document.createElement('div');
    errorDiv.className = 'error-notification';
    errorDiv.style.cssText = `
        position: fixed;
        top: 20px;
        right: 20px;
        background: linear-gradient(135deg, #f56565 0%, #e53e3e 100%);
        color: white;
        padding: 20px;
        border-radius: 8px;
        box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
        z-index: 9999;
        max-width: 400px;
        animation: slideInRight 0.3s ease;
    `;
    errorDiv.innerHTML = `
        <div style="display: flex; align-items: start; gap: 12px;">
            <div style="font-size: 24px;">⚠️</div>
            <div style="flex: 1;">
                <strong style="display: block; margin-bottom: 8px; font-size: 1.1em;">${title}</strong>
                <div style="font-size: 0.95em; line-height: 1.4;">${message}</div>
            </div>
        </div>
        <button onclick="this.parentElement.remove()" style="margin-top: 12px; padding: 8px 16px; background: white; color: #e53e3e; border: none; border-radius: 4px; cursor: pointer; font-weight: 600; width: 100%;">
            Dismiss
        </button>
    `;
    document.body.appendChild(errorDiv);

    // Auto-dismiss after 10 seconds
    setTimeout(() => {
        if (errorDiv.parentElement) {
            errorDiv.style.animation = 'slideOutRight 0.3s ease';
            setTimeout(() => errorDiv.remove(), 300);
        }
    }, 10000);

    // Add animation styles if not already present
    if (!document.getElementById('notification-animations')) {
        const style = document.createElement('style');
        style.id = 'notification-animations';
        style.textContent = `
            @keyframes slideInRight {
                from { transform: translateX(100%); opacity: 0; }
                to { transform: translateX(0); opacity: 1; }
            }
            @keyframes slideOutRight {
                from { transform: translateX(0); opacity: 1; }
                to { transform: translateX(100%); opacity: 0; }
            }
        `;
        document.head.appendChild(style);
    }
}

/**
 * Utility function to safely update element text content
 * @param {string} elementId - The ID of the element to update
 * @param {string} value - The value to set
 * @param {string} className - Optional class name to add
 */
function updateElement(elementId, value, className = null) {
    const element = document.getElementById(elementId);
    if (element) {
        element.textContent = value;
        if (className) {
            element.className = className;
        }
    }
}

// Initialize dashboard
document.addEventListener('DOMContentLoaded', async () => {
    Logger.info('BotFocus', 'Dashboard initializing...');

    // Load bot configuration first
    const configLoaded = await loadBotConfig();

    if (!configLoaded) {
        Logger.warn('BotFocus', 'Dashboard starting with fallback configuration');
    }

    // Wait for config to be ready before proceeding
    if (!configReady) {
        Logger.warn('BotFocus', 'Config not ready, waiting...');
        await new Promise(resolve => setTimeout(resolve, 100));

        if (!configReady) {
            showError('Configuration Not Ready', 'Dashboard may not function correctly. Some features will be disabled.');
        }
    }

    Logger.info('BotFocus', `Bot Focus Dashboard initialized for ${CONFIG.symbol}`);

    // Clear cached table state on page load to force fresh render
    const tbody = document.getElementById('positionOrdersTableBody');
    if (tbody) {
        tbody.dataset.lastContent = '';
    }

    initializeChart();
    fetchInitialData();
    startPeriodicTimers();
    attachEventListeners();

    // Reflect an already-active fleet halt on the compact header icon at load time.
    refreshFleetStatus();

    // Start config update polling
    startConfigUpdatePolling();
});

/**
 * Start config update polling
 * Checks for configuration changes every 5 minutes
 */
function startConfigUpdatePolling() {
    setInterval(checkForConfigUpdates, 300000); // 5 minutes
}

/**
 * Check for configuration updates
 * Polls backend for version changes and prompts user to reload
 */
async function checkForConfigUpdates() {
    try {
        const response = await fetch(`${API_ENDPOINTS.BOT_CONFIGS}?_t=${Date.now()}`, {
            credentials: 'include'
        });
        const data = await response.json();

        if (data.version && configVersion && data.version > configVersion) {
            Logger.info('BotFocus', 'Configuration update detected', {
                old: configVersion,
                new: data.version
            });
            configVersion = data.version;
            await refreshBotSelector();
        }
    } catch (error) {
        Logger.debug('Config update check failed (non-critical):', error);
    }
}

/**
 * Attach event listeners to UI buttons
 */
function attachEventListeners() {
    // Bot selector dropdown
    const botSelector = document.getElementById('botSelector');
    if (botSelector) {
        botSelector.addEventListener('change', handleBotSelectorChange);
    }

    // Pause/Resume Bot button
    const pauseBotBtn = document.getElementById('pauseBotBtn');
    if (pauseBotBtn) {
        pauseBotBtn.addEventListener('click', handlePauseResumeBot);
    }

    // Fleet Emergency Controls (Issue #493) - compact icon-only header trigger
    const fleetControlBtn = document.getElementById('fleetControlBtn');
    if (fleetControlBtn) {
        fleetControlBtn.addEventListener('click', openFleetControlModal);
    }

    // Per-bot toggle enable/disable (Phase 5)
    const botEnableToggleBtn = document.getElementById('botEnableToggleBtn');
    if (botEnableToggleBtn) {
        botEnableToggleBtn.addEventListener('click', handleToggleEnableBot);
    }

    // Per-bot Graduate / Demote (Phase 5)
    const btnGraduateLive = document.getElementById('btnGraduateLive');
    if (btnGraduateLive) {
        btnGraduateLive.addEventListener('click', handleGraduateOrDemoteClick);
    }

    // Per-bot reset override (Phase 5)
    const btnResetOverride = document.getElementById('btnResetOverride');
    if (btnResetOverride) {
        btnResetOverride.addEventListener('click', handleResetOverride);
    }

    // Create Position button
    const createPositionBtn = document.getElementById('createPositionBtn');
    if (createPositionBtn) {
        createPositionBtn.addEventListener('click', handleCreatePosition);
    }

    // Close Position button (if exists)
    const closePositionBtn = document.getElementById('closePositionBtn');
    if (closePositionBtn) {
        closePositionBtn.addEventListener('click', handleClosePosition);
    }

    // Profile switch button
    const switchProfileBtn = document.getElementById('switchProfileBtn');
    if (switchProfileBtn) {
        switchProfileBtn.addEventListener('click', handleProfileSwitch);
    }

    // Chart control buttons
    const chartBtns = document.querySelectorAll('.chart-btn');
    chartBtns.forEach((btn, index) => {
        btn.addEventListener('click', (e) => handleChartButtonClick(e, index));
    });

    // Bot Parameters Category Tabs
    const tabButtons = document.querySelectorAll('.param-tab');
    tabButtons.forEach(btn => {
        btn.addEventListener('click', () => {
            tabButtons.forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            const category = btn.getAttribute('data-category');
            currentParamCategory = category;

            document.querySelectorAll('.param-card').forEach(card => {
                if (category === 'all' || card.getAttribute('data-category') === category) {
                    card.classList.remove('hidden-by-filter');
                } else {
                    card.classList.add('hidden-by-filter');
                }
            });
        });
    });

    // Bot Parameters Collapse / Expand toggle
    const toggleBtn = document.getElementById('toggleParamsBtn');
    const paramsBody = document.getElementById('paramsBody');
    const toggleIcon = document.getElementById('toggleParamsIcon');
    const toggleText = document.getElementById('toggleParamsText');

    if (toggleBtn && paramsBody) {
        toggleBtn.addEventListener('click', () => {
            const isCollapsed = paramsBody.classList.toggle('collapsed');
            if (toggleIcon) toggleIcon.textContent = isCollapsed ? '▼' : '▲';
            if (toggleText) toggleText.textContent = isCollapsed ? 'Expand' : 'Collapse';
        });
    }
}

/**
 * Handle Pause/Resume Bot button click
 */
async function handlePauseResumeBot() {
    const btn = document.getElementById('pauseBotBtn');
    if (!btn) return;

    const isPaused = btn.classList.contains('paused');
    const action = isPaused ? 'restart' : 'stop';
    const actionText = isPaused ? 'Resume' : 'Pause';

    // Clarify fleet-wide scope in confirmation dialog
    const confirmMessage = isPaused
        ? 'Are you sure you want to resume all trading bots?'
        : 'Are you sure you want to pause all trading bots? This stops active trading execution across the fleet.';

    if (!confirm(confirmMessage)) {
        return;
    }

    // Disable button during operation
    btn.disabled = true;
    btn.innerHTML = `<span>⏳</span> ${actionText}ing all bots...`;

    try {
        const response = await fetch(`/api/bot-control/${action}`, {
            method: 'POST',
            credentials: 'include',  // Send session cookie for authentication
            headers: {
                'Content-Type': 'application/json'
            }
        });

        const data = await response.json();

        if (response.ok && data.status === 'success') {
            // Toggle button state and persist fleet-wide pause flag
            if (isPaused) {
                // Resuming - button becomes Pause All Bots
                btn.classList.remove('paused');
                btn.classList.add('btn-danger');
                btn.innerHTML = '<span>⏸</span> Pause All Bots';
                localStorage.setItem('fleetPaused', 'false');
                if (CONFIG) CONFIG.isPaused = false;
                syncBotStatusUI(CONFIG ? CONFIG.botId : null, true, false);
                showNotification('✓ All trading bots resumed successfully', 'success');
            } else {
                // Pausing - button becomes Resume All Bots
                btn.classList.add('paused');
                btn.classList.remove('btn-danger');
                btn.innerHTML = '<span>▶</span> Resume All Bots';
                localStorage.setItem('fleetPaused', 'true');
                if (CONFIG) CONFIG.isPaused = true;
                syncBotStatusUI(CONFIG ? CONFIG.botId : null, false, true);
                showNotification('✓ All trading bots paused successfully', 'success');
            }
        } else {
            const errDetail = data.message || data.detail || `Failed to ${action} bots`;
            throw new Error(errDetail);
        }
    } catch (error) {
        console.error(`Error ${action}ing bots:`, error);
        showNotification(`Error: ${error.message}`, 'error');

        // Reset button
        btn.innerHTML = isPaused ? '<span>▶</span> Resume All Bots' : '<span>⏸</span> Pause All Bots';
    } finally {
        btn.disabled = false;
    }
}

/**
 * Show notification message to user
 */
function showNotification(message, type = 'info') {
    // Create notification element
    const notification = document.createElement('div');
    notification.className = `notification notification-${type}`;
    notification.textContent = message;
    const bgColor = type === 'success' ? '#38a169' : type === 'error' ? '#e53e3e' : type === 'warning' ? '#dd6b20' : '#3182ce';
    notification.style.cssText = `
        position: fixed;
        top: 20px;
        right: 20px;
        padding: 15px 20px;
        background: ${bgColor};
        color: white;
        border-radius: 8px;
        box-shadow: 0 4px 12px rgba(0, 0, 0, 0.4);
        z-index: 10000;
        font-weight: 500;
        white-space: pre-line;
        max-width: 440px;
        line-height: 1.45;
        animation: slideIn 0.3s ease;
    `;

    document.body.appendChild(notification);

    // Remove after 4 seconds (6s for error/warning)
    const timeout = (type === 'error' || type === 'warning') ? 6000 : 4000;
    setTimeout(() => {
        notification.style.animation = 'slideOut 0.3s ease';
        setTimeout(() => notification.remove(), 300);
    }, timeout);
}

/**
 * Show inline operation alert banner above active position & orders table
 */
function showPositionOperationAlert(message, type = 'info', autoDismissMs = 0) {
    const alertEl = document.getElementById('positionOperationAlert');
    if (!alertEl) return;

    if (!message) {
        alertEl.style.display = 'none';
        alertEl.innerHTML = '';
        return;
    }

    const typeClass = type === 'success' ? 'alert-success' : type === 'error' || type === 'danger' ? 'alert-danger' : type === 'warning' ? 'alert-warning' : 'alert-info';
    const icon = type === 'success' ? '✅' : type === 'error' || type === 'danger' ? '❌' : type === 'warning' ? '⚠️' : 'ℹ️';

    alertEl.className = `position-operation-alert ${typeClass}`;
    alertEl.innerHTML = `
        <div style="display: flex; align-items: center; gap: 8px;">
            <span>${icon}</span>
            <span>${message}</span>
        </div>
        <button type="button" class="alert-close-btn" onclick="showPositionOperationAlert(null)" aria-label="Close alert">&times;</button>
    `;
    alertEl.style.display = 'flex';

    if (autoDismissMs > 0) {
        setTimeout(() => {
            if (alertEl.textContent.includes(message)) {
                alertEl.style.display = 'none';
                alertEl.innerHTML = '';
            }
        }, autoDismissMs);
    }
}

/**
 * Handle profile switch button click
 *
 * CRITICAL SAFETY FEATURE: This function implements a two-step confirmation
 * process when switching to live trading mode to prevent accidental activation
 * of real-money trading.
 *
 * Flow:
 * 1. Fetch current profile from backend
 * 2. Determine target profile (paper ↔ live)
 * 3. Show first confirmation dialog
 * 4. If switching to LIVE, show second "Real Money" warning dialog
 * 5. Disable button and show loading state
 * 6. Call backend API to switch profile
 * 7. Backend checks for open positions (blocks if any exist)
 * 8. Backend forwards to VM API
 * 9. VM updates profile file and restarts bots
 * 10. Update UI badge and refresh data
 *
 * Safety features:
 * - Double confirmation for live mode
 * - Position blocking on backend (cannot switch with open positions)
 * - Rate limiting on VM (5-second cooldown)
 * - Visual feedback (loading state, notifications)
 *
 * @async
 * @returns {Promise<void>}
 */

/**
 * Get current profile with caching (v5.0.0)
 *
 * Fetches the current trading profile (paper/live) with 60-second cache.
 * Reduces API calls from once per trade history update (every 10s) to once per minute.
 *
 * @param {boolean} forceRefresh - Bypass cache and fetch fresh value
 * @returns {Promise<string>} Current profile ("paper" or "live")
 */
async function getCurrentProfile(forceRefresh = false) {
    const now = Date.now();
    const age = now - _profileCache.timestamp;

    // Return cached value if valid and not forcing refresh
    if (!forceRefresh && _profileCache.value && age < _profileCache.ttl) {
        console.log(`[PROFILE] Using cached value: ${_profileCache.value.toUpperCase()} (age: ${Math.round(age/1000)}s)`);
        return _profileCache.value;
    }

    // Fetch fresh value
    try {
        console.log('[PROFILE] Fetching from API...');
        const response = await fetch('/api/bot-control/current-profile');

        if (response.ok) {
            const data = await response.json();
            _profileCache.value = data.profile || 'paper';
            _profileCache.isOffline = false;
            _profileCache.timestamp = now;
            console.log(`[PROFILE] Fetched: ${_profileCache.value.toUpperCase()}`);
        } else {
            console.warn(`[PROFILE] API returned ${response.status} (VM unreachable/error)`);
            _profileCache.value = 'offline';
            _profileCache.isOffline = true;
            _profileCache.timestamp = now;
        }
    } catch (error) {
        console.error('[PROFILE] Fetch failed (VM unreachable):', error);
        _profileCache.value = 'offline';
        _profileCache.isOffline = true;
        _profileCache.timestamp = now;
    }

    return _profileCache.value;
}

/**
 * Invalidate profile cache (v5.0.0)
 *
 * Forces next getCurrentProfile() call to fetch fresh value.
 * Called after profile switches to immediately reflect the change.
 */
function invalidateProfileCache() {
    console.log('[PROFILE] Cache invalidated');
    _profileCache.timestamp = 0;
}

async function handleProfileSwitch() {
    const btn = document.getElementById('switchProfileBtn');
    if (!btn) return;

    try {
        // Step 1: Get current profile from backend
        console.log('[PROFILE-SWITCH] Fetching current profile...');
        let currentProfile = 'paper';
        try {
            const currentResponse = await fetch('/api/bot-control/current-profile');
            const currentData = await currentResponse.json();
            currentProfile = currentData.profile || 'paper';
        } catch (e) {
            console.warn('[PROFILE-SWITCH] Could not fetch current profile, using fallback:', e);
            currentProfile = _profileCache.value || 'paper';
        }
        const newProfile = currentProfile === 'paper' ? 'live' : 'paper';
        const targetDesc = newProfile === 'live' ? 'LIVE TRADING (REAL MONEY)' : 'PAPER TRADING (TEST MODE)';
        console.log(`[PROFILE-SWITCH] Current: ${currentProfile}, Target: ${newProfile}`);

        // Step 2: Check if bots are currently running via bot overview data
        console.log('[PROFILE-SWITCH] Checking bot status via bot overview...');
        let botsRunning = false;
        try {
            const overviewResponse = await fetch(CONFIG.apiEndpoints.botOverview);
            const overviewData = await overviewResponse.json();
            const botKey = `bot${CONFIG.botId}`;
            const botData = overviewData[botKey];
            if (botData && botData.lastHeartbeat) {
                const heartbeatTime = new Date(botData.lastHeartbeat);
                const ageMinutes = (new Date() - heartbeatTime) / 1000 / 60;
                botsRunning = ageMinutes < 2; // Active if heartbeat within 2 minutes
            }
        } catch (e) {
            console.warn('[PROFILE-SWITCH] Could not check heartbeat age:', e);
        }

        // Step 3: Clear and intuitive confirmation workflow (single-action pause & switch)
        if (botsRunning) {
            const confirmMsg = `⚠️ SWITCH TRADING MODE TO ${targetDesc}?\n\n` +
                `Bots are currently running in ${currentProfile.toUpperCase()} mode.\n\n` +
                `Proceeding will automatically:\n` +
                `1. Gracefully pause active bots\n` +
                `2. Switch broker configuration to ${newProfile.toUpperCase()}\n` +
                `3. Restart bots in ${newProfile.toUpperCase()} mode\n\n` +
                `Click OK to Pause & Switch.`;

            if (!confirm(confirmMsg)) {
                console.log('[PROFILE-SWITCH] User cancelled at running-bots prompt');
                return;
            }
        } else {
            if (!confirm(`Switch trading mode to ${targetDesc}?`)) {
                console.log('[PROFILE-SWITCH] User cancelled at confirmation');
                return;
            }
        }

        // Extra confirmation if entering LIVE mode (real money safety check)
        if (newProfile === 'live') {
            if (!confirm('⚠️ FINAL WARNING: REAL MONEY TRADING\n\n' +
                        'This will execute live orders with REAL CAPITAL on Interactive Brokers.\n\n' +
                        'Click OK to proceed.')) {
                console.log('[PROFILE-SWITCH] User cancelled at live confirmation');
                return;
            }
        }

        // Step 4: If bots were running, gracefully pause them first
        btn.disabled = true;
        if (botsRunning) {
            btn.innerHTML = '<span>⏳</span> Pausing bots...';
            console.log('[PROFILE-SWITCH] Gracefully pausing bots before switch...');
            try {
                const stopResponse = await fetch('/api/bot-control/stop', {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'Content-Type': 'application/json'}
                });
                if (!stopResponse.ok) {
                    const stopErr = await stopResponse.json().catch(() => ({}));
                    throw new Error(stopErr.detail || stopErr.message || 'Failed to pause bots');
                }
                console.log('[PROFILE-SWITCH] Bots paused. Waiting 3s for state save...');
                await new Promise(r => setTimeout(r, 3000));
            } catch (err) {
                console.error('[PROFILE-SWITCH] Error stopping bots:', err);
                throw new Error(`Could not safely pause bots before switch: ${err.message}`);
            }
        }

        // Step 5: Call backend API to switch profile
        btn.innerHTML = `<span>⏳</span> Switching to ${newProfile.toUpperCase()}...`;
        console.log(`[PROFILE-SWITCH] Calling API: POST /api/bot-control/switch-profile (profile=${newProfile})`);

        const response = await fetch('/api/bot-control/switch-profile', {
            method: 'POST',
            credentials: 'include',  // Send session cookie for authentication
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({profile: newProfile})
        });

        const result = await response.json();

        // Step 6: Handle response
        if (response.ok && result.status === 'success') {
            console.log(`[PROFILE-SWITCH] ✅ SUCCESS: Switched to ${newProfile} mode`);
            showNotification(`✓ Switched to ${newProfile.toUpperCase()} mode. Bots restarting...`, 'success');

            // Invalidate profile cache to force immediate refresh
            invalidateProfileCache();

            // Update mode indicator immediately (optimistic UI update)
            updateModeIndicator(newProfile);

            // Reset pause button to active state (bots auto-restart after profile switch)
            const pauseBtn = document.getElementById('pauseBotBtn');
            if (pauseBtn) {
                pauseBtn.classList.remove('paused');
                pauseBtn.classList.add('btn-danger');
                pauseBtn.innerHTML = '<span>⏸</span> Pause All Bots';
                pauseBtn.disabled = false;
                console.log('[PROFILE-SWITCH] Reset pause button to active state (bots restarting)');
            }
            localStorage.setItem('fleetPaused', 'false');

            // Refresh data after 5 seconds to allow bots to restart
            console.log('[PROFILE-SWITCH] Scheduling data refresh in 5 seconds...');
            setTimeout(() => {
                console.log('[PROFILE-SWITCH] Refreshing dashboard data...');
                fetchInitialData();
            }, 5000);
        } else {
            const errorMsg = result.detail || result.message || 'Switch failed';
            console.error(`[PROFILE-SWITCH] Backend error: ${errorMsg}`);
            throw new Error(errorMsg);
        }

    } catch (error) {
        console.error(`[PROFILE-SWITCH] ❌ ERROR: ${error.message}`);
        showNotification(`❌ Profile switch failed: ${error.message}`, 'error');
    } finally {
        const btn = document.getElementById('switchProfileBtn');
        if (btn) {
            btn.disabled = false;
            updateSwitchButtonText();
        }
    }
}

/**
 * Update mode indicator badge in header
 *
 * Changes the badge color and text based on current trading mode:
 * - Paper mode: Blue badge with "📝 PAPER MODE"
 * - Live mode: Red pulsing badge with "⚠️ LIVE MODE"
 *
 * The pulsing animation on live mode serves as a constant visual reminder
 * that real money is at risk.
 *
 * @param {string} profile - Current profile ("paper" or "live")
 */
function updateModeIndicator(profile) {
    const badge = document.getElementById('modeBadge');
    if (badge) {
        if (profile === 'offline' || _profileCache.isOffline) {
            badge.textContent = '⚠️ VM OFFLINE / UNREACHABLE';
            badge.className = 'mode-badge offline';
        } else if (profile === 'live') {
            // LIVE MODE: Green/Red pulsing badge for high visibility
            badge.textContent = '🟢 LIVE TRADING (REAL MONEY)';
            badge.className = 'mode-badge live';
        } else {
            // PAPER MODE: Blue static badge
            badge.textContent = '📝 PAPER MODE';
            badge.className = 'mode-badge paper';
        }
    }

    // Update custom bot header mode pill
    const customModePill = document.getElementById('customBotModePill');
    if (customModePill) {
        customModePill.className = `custom-bot-mode-pill ${profile}`;
        customModePill.textContent = (profile || 'paper').toUpperCase();
    }

    console.log(`[MODE-INDICATOR] Updating badge to: ${profile}`);
}

/**
 * Update per-bot controls (Phase 5 / Issue #113)
 * Updates Enable/Disable button, Graduate/Demote button, and Reset Override button
 */
function updatePerBotControls(selectedBot) {
    if (!selectedBot && CONFIG) {
        selectedBot = {
            name: CONFIG.botName,
            symbol: CONFIG.symbol,
            enabled: CONFIG.enabled !== false,
            profile: CONFIG.profile || CONFIG.tradingProfile || 'paper',
            is_overridden: !!CONFIG.is_overridden
        };
    }
    if (!selectedBot) return;

    const botName = selectedBot.name;
    const botSymbol = (selectedBot.symbol || '').toUpperCase();
    const isLive = (selectedBot.profile === 'live' || selectedBot.trading_mode === 'live');
    const isEnabled = selectedBot.enabled !== false;
    const isOverridden = !!selectedBot.is_overridden;

    // 1. Update Mode Badge & Port
    updateModeIndicator(_profileCache.isOffline ? 'offline' : (isLive ? 'live' : 'paper'));

    const portEl = document.getElementById('tradingPort');
    if (portEl) {
        portEl.textContent = isLive ? '4001 (Live)' : '4002 (Gateway)';
    }

    // 2. Update Enable / Disable Button
    const enableBtn = document.getElementById('botEnableToggleBtn');
    const enableIcon = document.getElementById('botEnableToggleIcon');
    const enableText = document.getElementById('botEnableToggleText');
    if (enableBtn) {
        if (isEnabled) {
            if (enableIcon) enableIcon.textContent = '⏸';
            if (enableText) enableText.textContent = 'Disable Bot';
            enableBtn.className = 'btn btn-action btn-warning';
            enableBtn.title = `Disable ${botSymbol} bot at runtime`;
        } else {
            if (enableIcon) enableIcon.textContent = '▶️';
            if (enableText) enableText.textContent = 'Enable Bot';
            enableBtn.className = 'btn btn-action btn-success';
            enableBtn.title = `Enable ${botSymbol} bot at runtime`;
        }
    }

    // 3. Update Graduate / Demote Button
    const gradBtn = document.getElementById('btnGraduateLive');
    const gradIcon = document.getElementById('btnGraduateLiveIcon');
    const gradText = document.getElementById('btnGraduateLiveText');
    if (gradBtn) {
        if (isLive) {
            if (gradIcon) gradIcon.textContent = '🧪';
            if (gradText) gradText.textContent = 'Demote to Paper';
            gradBtn.className = 'btn btn-profile-switch switch-to-paper';
            gradBtn.title = `Demote ${botSymbol} to paper trading`;
        } else {
            if (gradIcon) gradIcon.textContent = '🚀';
            if (gradText) gradText.textContent = 'Graduate to Live';
            gradBtn.className = 'btn btn-profile-switch switch-to-live';
            gradBtn.title = `Graduate ${botSymbol} to Live real-money trading`;
        }
    }

    // 4. Update Reset Override Button
    const resetBtn = document.getElementById('btnResetOverride');
    if (resetBtn) {
        if (isOverridden) {
            resetBtn.style.display = 'inline-flex';
            resetBtn.title = `Reset ${botSymbol} runtime override to bots.json config baseline`;
        } else {
            resetBtn.style.display = 'none';
        }
    }
}

/**
 * Toggle active bot enable/disable state at runtime (Phase 5 / Issue #113)
 */
async function handleToggleEnableBot() {
    if (!CONFIG || !CONFIG.botName) {
        showNotification('No active bot selected', 'error');
        return;
    }
    const botName = CONFIG.botName;
    const isCurrentlyEnabled = CONFIG.enabled !== false;
    const action = isCurrentlyEnabled ? 'disable' : 'enable';
    const actionDesc = isCurrentlyEnabled ? 'disabling' : 'enabling';

    showNotification(`Requesting ${actionDesc} ${CONFIG.symbol}...`, 'info');

    try {
        const response = await fetch(`/api/bot-control/bots/${botName}/${action}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ bot_name: botName })
        });
        const data = await response.json();
        if (response.ok && data.status === 'success') {
            showNotification(`✓ Bot ${CONFIG.symbol} ${action}d successfully`, 'success');
            // Clear cache and reload
            document.querySelectorAll('[data-last-content]').forEach(el => { delete el.dataset.lastContent; });
            await loadBotConfig();
            await fetchInitialData();
        } else {
            showNotification(`❌ Failed to ${action} bot: ${data.message || data.detail || 'Unknown error'}`, 'error');
        }
    } catch (err) {
        showNotification(`❌ Error contacting bot control API: ${err.message}`, 'error');
    }
}

/**
 * Handle Graduate / Demote button click
 */
function handleGraduateOrDemoteClick() {
    if (!CONFIG || !CONFIG.botName) return;
    const isLive = (CONFIG.profile === 'live' || CONFIG.trading_mode === 'live');
    if (isLive) {
        handleDemoteBot();
    } else {
        openGraduateModal();
    }
}

/**
 * Open Graduate to Live modal with pre-flight check
 */
async function openGraduateModal() {
    if (!CONFIG) return;
    const modal = document.getElementById('graduateLiveModal');
    const symEl = document.getElementById('modal-graduate-symbol');
    const echoSymEl = document.getElementById('modalEchoSymbol');
    const inputEl = document.getElementById('modalEchoSymbolInput');
    const checkEl = document.getElementById('modalConfirmLiveCheck');
    const alertEl = document.getElementById('modal-graduate-alert');
    const confirmBtn = document.getElementById('modalConfirmGraduateBtn');

    if (symEl) symEl.textContent = CONFIG.symbol;
    if (echoSymEl) echoSymEl.textContent = CONFIG.symbol;
    if (inputEl) inputEl.value = '';
    if (checkEl) checkEl.checked = false;
    if (confirmBtn) confirmBtn.disabled = true;
    if (alertEl) alertEl.style.display = 'none';

    // Reset gate indicators to pending
    ['gateFlatness', 'gateOrders', 'gateQuiescence', 'gatePort', 'gateArchival'].forEach(id => {
        const el = document.getElementById(id);
        const icon = document.getElementById(id + 'Icon');
        if (el) {
            el.className = 'gate-item';
        }
        if (icon) icon.textContent = '⏳';
    });

    if (modal) modal.style.display = 'flex';

    // Run preview preflight check on Gate 1 (flatness)
    try {
        const res = await fetch(`/api/bot-control/verify-flatness/${CONFIG.symbol}`);
        const flatness = await res.json();
        const gate1 = document.getElementById('gateFlatness');
        const gate1Icon = document.getElementById('gateFlatnessIcon');
        const gate1Detail = document.getElementById('gateFlatnessDetail');
        if (res.ok && flatness.is_flat) {
            if (gate1) gate1.className = 'gate-item pass';
            if (gate1Icon) gate1Icon.textContent = '✅';
            if (gate1Detail) gate1Detail.textContent = 'Flatness verified: 0 shares, 0 options across all layers';
        } else {
            if (gate1) gate1.className = 'gate-item blocked';
            if (gate1Icon) gate1Icon.textContent = '❌';
            if (gate1Detail) gate1Detail.textContent = flatness.blocking_reasons?.join(', ') || 'Position open or check failed';
        }
    } catch (e) {
        console.warn('Pre-flight flatness check error:', e);
    }
}

function closeGraduateModal() {
    const modal = document.getElementById('graduateLiveModal');
    if (modal) modal.style.display = 'none';
}

function validateGraduateConfirmation() {
    const checkEl = document.getElementById('modalConfirmLiveCheck');
    const inputEl = document.getElementById('modalEchoSymbolInput');
    const confirmBtn = document.getElementById('modalConfirmGraduateBtn');
    if (!checkEl || !inputEl || !confirmBtn || !CONFIG) return;

    const isChecked = checkEl.checked;
    const isSymbolMatch = inputEl.value.trim().toUpperCase() === CONFIG.symbol.toUpperCase();
    confirmBtn.disabled = !(isChecked && isSymbolMatch);
}

/**
 * Execute promotion to Live with 5 pre-flight gates
 */
async function executeGraduateLive() {
    if (!CONFIG || !CONFIG.botName) return;
    const confirmBtn = document.getElementById('modalConfirmGraduateBtn');
    const alertEl = document.getElementById('modal-graduate-alert');
    const alertText = document.getElementById('modal-graduate-alert-text');
    if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.textContent = 'Verifying Gates & Promoting...';
    }
    if (alertEl) alertEl.style.display = 'none';

    try {
        const response = await fetch(`/api/bot-control/bots/${CONFIG.botName}/promote`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                confirm_live: true,
                symbol: CONFIG.symbol
            })
        });

        const data = await response.json();
        if (response.ok && data.status === 'success') {
            showNotification(`🎉 ${CONFIG.symbol} successfully graduated to LIVE trading!`, 'success');
            closeGraduateModal();
            document.querySelectorAll('[data-last-content]').forEach(el => { delete el.dataset.lastContent; });
            await loadBotConfig();
            await fetchInitialData();
        } else {
            // Blocked by pre-flight gate or error
            let errMsg = data.message || 'Promotion blocked by pre-flight gates.';
            if (data.blocking_reasons && Array.isArray(data.blocking_reasons)) {
                errMsg = '<strong>Promotion Blocked:</strong><ul style="margin: 6px 0 0 16px; padding: 0;">' +
                    data.blocking_reasons.map(r => `<li>${r}</li>`).join('') + '</ul>';
            }
            if (alertText) alertText.innerHTML = errMsg;
            if (alertEl) alertEl.style.display = 'block';

            // Update gate item UI if gate failures are present
            if (data.blocking_reasons) {
                data.blocking_reasons.forEach(r => {
                    if (r.includes('flatness') || r.includes('Gate 1')) {
                        const g = document.getElementById('gateFlatness');
                        if (g) g.className = 'gate-item blocked';
                        const i = document.getElementById('gateFlatnessIcon');
                        if (i) i.textContent = '❌';
                    }
                    if (r.includes('order') || r.includes('Gate 2')) {
                        const g = document.getElementById('gateOrders');
                        if (g) g.className = 'gate-item blocked';
                        const i = document.getElementById('gateOrdersIcon');
                        if (i) i.textContent = '❌';
                    }
                    if (r.includes('window') || r.includes('quiescence') || r.includes('Gate 3')) {
                        const g = document.getElementById('gateQuiescence');
                        if (g) g.className = 'gate-item blocked';
                        const i = document.getElementById('gateQuiescenceIcon');
                        if (i) i.textContent = '❌';
                    }
                    if (r.includes('collision') || r.includes('Client ID') || r.includes('Gate 4')) {
                        const g = document.getElementById('gatePort');
                        if (g) g.className = 'gate-item blocked';
                        const i = document.getElementById('gatePortIcon');
                        if (i) i.textContent = '❌';
                    }
                });
            }
        }
    } catch (err) {
        if (alertText) alertText.textContent = `Communication error: ${err.message}`;
        if (alertEl) alertEl.style.display = 'block';
    } finally {
        if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.textContent = '🚀 Confirm Promotion to LIVE';
        }
    }
}

/**
 * Handle Demote to Paper (Path A or prompts Path B on conflict)
 */
async function handleDemoteBot() {
    if (!CONFIG || !CONFIG.botName) return;
    showNotification(`Verifying flatness and demoting ${CONFIG.symbol}...`, 'info');

    try {
        const response = await fetch(`/api/bot-control/bots/${CONFIG.botName}/demote`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ bot_name: CONFIG.botName })
        });

        const data = await response.json();
        if (response.ok && data.status === 'success') {
            showNotification(`✓ ${CONFIG.symbol} successfully demoted to Paper trading`, 'success');
            document.querySelectorAll('[data-last-content]').forEach(el => { delete el.dataset.lastContent; });
            await loadBotConfig();
            await fetchInitialData();
        } else if (response.status === 409) {
            // Open positions exist - prompt for Emergency Flatten & Demote
            openEmergencyFlattenModal();
        } else {
            showNotification(`❌ Demotion failed: ${data.message || data.detail || 'Unknown error'}`, 'error');
        }
    } catch (err) {
        showNotification(`❌ Error contacting bot control API: ${err.message}`, 'error');
    }
}

function openEmergencyFlattenModal() {
    if (!CONFIG) return;
    const modal = document.getElementById('emergencyFlattenModal');
    const symEl = document.getElementById('modal-flatten-symbol');
    const checkEl = document.getElementById('modalConfirmFlattenCheck');
    const confirmBtn = document.getElementById('modalConfirmFlattenBtn');

    if (symEl) symEl.textContent = CONFIG.symbol;
    if (checkEl) checkEl.checked = false;
    if (confirmBtn) confirmBtn.disabled = true;
    if (modal) modal.style.display = 'flex';
}

function closeEmergencyFlattenModal() {
    const modal = document.getElementById('emergencyFlattenModal');
    if (modal) modal.style.display = 'none';
}

function validateFlattenConfirmation() {
    const checkEl = document.getElementById('modalConfirmFlattenCheck');
    const confirmBtn = document.getElementById('modalConfirmFlattenBtn');
    if (checkEl && confirmBtn) {
        confirmBtn.disabled = !checkEl.checked;
    }
}

/**
 * Execute Emergency Flatten & Demote (Path B)
 */
async function executeEmergencyFlatten() {
    if (!CONFIG || !CONFIG.botName) return;
    const confirmBtn = document.getElementById('modalConfirmFlattenBtn');
    if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.textContent = 'Liquidating on Port 4001 & Demoting...';
    }

    try {
        const response = await fetch(`/api/bot-control/bots/${CONFIG.botName}/emergency-flatten-and-demote`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                confirm_emergency_flatten: true,
                symbol: CONFIG.symbol
            })
        });

        const data = await response.json();
        if (response.ok && data.status === 'success') {
            showNotification(`🚨 Emergency flatten completed. ${CONFIG.symbol} demoted to Paper.`, 'success');
            closeEmergencyFlattenModal();
            document.querySelectorAll('[data-last-content]').forEach(el => { delete el.dataset.lastContent; });
            await loadBotConfig();
            await fetchInitialData();
        } else {
            showNotification(`❌ Emergency flatten failed: ${data.message || 'Check IBKR gateway logs'}`, 'error');
        }
    } catch (err) {
        showNotification(`❌ Communication error: ${err.message}`, 'error');
    } finally {
        if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.textContent = '🚨 Liquidate & Demote Now';
        }
    }
}

/**
 * Fleet Emergency Controls (Issue #493).
 * The authoritative state is the VM fleet ledger from GET /fleet/status -
 * deliberately not fleetPaused or is_trading, which describe other mechanisms.
 */
const FLEET_ACTION_CONFIG = {
    cancel_all: {
        endpoint: API_ENDPOINTS.BOT_CONTROL.FLEET_CANCEL_ALL,
        checkboxId: 'fleetCancelAllCheck',
        tokenId: null,
        token: null,
        buttonId: 'fleetCancelAllBtn',
        bodyToken: 'confirm_fleet_cancel_all',
        label: 'cancel-all'
    },
    flatten_all: {
        endpoint: API_ENDPOINTS.BOT_CONTROL.FLEET_FLATTEN_ALL,
        checkboxId: 'fleetFlattenAllCheck',
        tokenId: 'fleetFlattenAllTokenInput',
        token: 'FLATTEN ALL',
        buttonId: 'fleetFlattenAllBtn',
        bodyToken: 'confirm_fleet_flatten_all',
        label: 'flatten-all'
    },
    clear: {
        endpoint: API_ENDPOINTS.BOT_CONTROL.FLEET_CLEAR,
        checkboxId: 'fleetClearCheck',
        tokenId: 'fleetClearTokenInput',
        token: 'CLEAR',
        buttonId: 'fleetClearBtn',
        bodyToken: 'confirm_fleet_clear',
        label: 'clear'
    }
};

function openFleetControlModal() {
    const modal = document.getElementById('fleetControlModal');
    if (!modal) return;

    Object.keys(FLEET_ACTION_CONFIG).forEach(key => {
        const cfg = FLEET_ACTION_CONFIG[key];
        const checkEl = document.getElementById(cfg.checkboxId);
        if (checkEl) checkEl.checked = false;
        const tokenEl = cfg.tokenId ? document.getElementById(cfg.tokenId) : null;
        if (tokenEl) tokenEl.value = '';
        validateFleetActionConfirmation(key);
    });

    const errorEl = document.getElementById('fleetStatusError');
    if (errorEl) {
        errorEl.textContent = '';
        errorEl.style.display = 'none';
    }
    const statusEl = document.getElementById('fleetStatusDisplay');
    if (statusEl) statusEl.textContent = 'Loading fleet status...';

    modal.style.display = 'flex';
    refreshFleetStatus();
}

function closeFleetControlModal() {
    const modal = document.getElementById('fleetControlModal');
    if (modal) modal.style.display = 'none';
}

window.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    const modal = document.getElementById('fleetControlModal');
    if (modal && modal.style.display && modal.style.display !== 'none') {
        closeFleetControlModal();
    }
});

function validateFleetActionConfirmation(action) {
    const cfg = FLEET_ACTION_CONFIG[action];
    if (!cfg) return false;

    const checkEl = document.getElementById(cfg.checkboxId);
    const tokenEl = cfg.tokenId ? document.getElementById(cfg.tokenId) : null;
    const btn = document.getElementById(cfg.buttonId);
    const confirmed = !!(checkEl && checkEl.checked) &&
        (!cfg.token || !!(tokenEl && tokenEl.value.trim() === cfg.token));

    if (btn) btn.disabled = !confirmed;
    return confirmed;
}

function updateFleetControlTrigger(status) {
    const btn = document.getElementById('fleetControlBtn');
    if (!btn) return;
    const dot = document.getElementById('fleetHaltDot');
    const halted = !!(status && status.halt_entries === true);
    const error = !!(status && status.status === 'error');
    const title = error
        ? 'Fleet control status error - open Fleet Emergency Controls'
        : halted
            ? 'Fleet entries halted - open Fleet Emergency Controls'
            : 'Fleet Emergency Controls';
    btn.title = title;
    btn.setAttribute('aria-label', title);
    if (dot) {
        dot.style.display = (halted || error) ? 'inline-block' : 'none';
        dot.style.background = error ? '#ef4444' : '#f59e0b';
    }
}

function renderFleetStatus(status) {
    const display = document.getElementById('fleetStatusDisplay');
    if (!display) return;

    display.innerHTML = '';
    const addLine = (label, value) => {
        const line = document.createElement('div');
        const key = document.createElement('span');
        key.textContent = `${label}: `;
        const val = document.createElement('strong');
        val.textContent = (value === undefined || value === null || value === '') ? '—' : String(value);
        line.appendChild(key);
        line.appendChild(val);
        display.appendChild(line);
    };

    if (!status || typeof status !== 'object') {
        addLine('fleet_status', 'unavailable');
        return;
    }

    if (status.status && status.status !== 'ok') {
        addLine('fleet_status', status.status);
    }
    if (status.error) {
        addLine('status_error', status.error);
    }
    addLine('halt_entries', status.halt_entries);
    addLine('generation', status.generation);
    addLine('action', status.action);
    addLine('command_id', status.command_id);
    addLine('issued_at_utc', status.issued_at_utc);
    addLine('expires_at_utc', status.expires_at_utc);
    addLine('command_executable', status.command_executable);
    addLine('server_time_utc', status.server_time_utc);

    const rawAcks = status.acks || status.per_bot_acks || status.bot_acks || {};
    const entries = Array.isArray(rawAcks)
        ? rawAcks.map(ack => [ack && (ack.bot_name || ack.bot || ack.name) || 'bot', ack || {}])
        : Object.entries(rawAcks);
    if (!entries.length) {
        addLine('per_bot_acks', 'none reported');
        return;
    }
    addLine('per_bot_acks', `${entries.length} reported`);
    entries.forEach(([bot, ack]) => {
        let detail = ack.status || 'unknown';
        if (ack.error) detail += ` - error: ${ack.error}`;
        if (ack.cancelled_count !== undefined && ack.cancelled_count !== null) {
            detail += ` (cancelled: ${ack.cancelled_count})`;
        }
        addLine(String(bot), detail);
    });
}

async function refreshFleetStatus() {
    const errorEl = document.getElementById('fleetStatusError');
    const display = document.getElementById('fleetStatusDisplay');
    try {
        const response = await fetch(API_ENDPOINTS.BOT_CONTROL.FLEET_STATUS, {
            credentials: 'include',
            headers: { 'Content-Type': 'application/json' }
        });
        let data = null;
        try {
            data = await response.json();
        } catch (parseErr) {
            data = null;
        }
        if (!response.ok) {
            const detail = data && (data.detail || data.message);
            throw new Error(detail ? String(detail) : `HTTP ${response.status}`);
        }
        if (errorEl) {
            errorEl.textContent = '';
            errorEl.style.display = 'none';
        }
        renderFleetStatus(data);
        updateFleetControlTrigger(data);
        return data;
    } catch (err) {
        const message = err && err.message ? err.message : 'unknown error';
        if (errorEl) {
            errorEl.textContent = `⚠️ Unable to load fleet status: ${message}`;
            errorEl.style.display = 'block';
        }
        if (display) display.textContent = 'Fleet status unavailable.';
        return null;
    }
}

async function executeFleetAction(action) {
    const cfg = FLEET_ACTION_CONFIG[action];
    if (!cfg) return;
    if (!validateFleetActionConfirmation(action)) {
        showNotification(`❌ Confirm ${cfg.label} before running it.`, 'warning');
        return;
    }

    const body = { scope: 'ALL', requested_by: 'dashboard' };
    body[cfg.bodyToken] = true;

    Object.keys(FLEET_ACTION_CONFIG).forEach(key => {
        const btn = document.getElementById(FLEET_ACTION_CONFIG[key].buttonId);
        if (btn) btn.disabled = true;
    });
    const refreshBtn = document.getElementById('fleetStatusRefreshBtn');
    if (refreshBtn) refreshBtn.disabled = true;

    try {
        const response = await fetch(cfg.endpoint, {
            method: 'POST',
            credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        let data = null;
        try {
            data = await response.json();
        } catch (parseErr) {
            data = null;
        }
        if (!response.ok) {
            const detail = data && (data.detail || data.message);
            throw new Error(detail ? String(detail) : `HTTP ${response.status}`);
        }
        showNotification(`✓ Fleet ${cfg.label} issued (scope ALL).`, 'success');
        const checkEl = document.getElementById(cfg.checkboxId);
        if (checkEl) checkEl.checked = false;
        const tokenEl = cfg.tokenId ? document.getElementById(cfg.tokenId) : null;
        if (tokenEl) tokenEl.value = '';
    } catch (err) {
        const message = err && err.message ? err.message : 'unknown error';
        showNotification(`❌ Fleet ${cfg.label} failed: ${message}`, 'error');
    } finally {
        Object.keys(FLEET_ACTION_CONFIG).forEach(key => validateFleetActionConfirmation(key));
        if (refreshBtn) refreshBtn.disabled = false;
        await refreshFleetStatus();
    }
}

/**
 * Reset bot runtime override to config baseline (M8)
 */
async function handleResetOverride() {
    if (!CONFIG || !CONFIG.botName) return;
    if (!confirm(`Reset ${CONFIG.symbol} runtime override to bots.json configuration baseline?`)) return;

    showNotification(`Resetting override for ${CONFIG.symbol}...`, 'info');
    try {
        const response = await fetch(`/api/bot-control/bots/${CONFIG.botName}/reset-override`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ bot_name: CONFIG.botName })
        });
        const data = await response.json();
        if (response.ok && data.status === 'success') {
            showNotification(`✓ ${CONFIG.symbol} override reset to config baseline`, 'success');
            document.querySelectorAll('[data-last-content]').forEach(el => { delete el.dataset.lastContent; });
            await loadBotConfig();
            await fetchInitialData();
        } else {
            showNotification(`❌ Reset failed: ${data.message || data.detail}`, 'error');
        }
    } catch (err) {
        showNotification(`❌ Communication error: ${err.message}`, 'error');
    }
}

/**
 * Trade History Mode Filter Handler
 */
function setPortfolioFilter(mode) {
    if (!['live', 'paper', 'all'].includes(mode)) return;
    localStorage.setItem('portfolioFilter', mode);

    ['live', 'paper', 'all'].forEach(m => {
        const btn = document.getElementById(`filterBtn${m.charAt(0).toUpperCase() + m.slice(1)}`);
        if (btn) {
            if (m === mode) btn.classList.add('active');
            else btn.classList.remove('active');
        }
    });

    // Refresh trade history table to reflect filtered mode for selected bot
    updateTradeHistory();
}

/**
 * Update switch button text based on current mode
 *
 * Fetches current profile from backend and updates:
 * 1. Button text to show opposite mode ("Switch to LIVE" or "Switch to PAPER")
 * 2. Mode indicator badge color and text
 *
 * This function is called:
 * - On page load (fetchInitialData)
 * - Every 10 seconds (startPeriodicUpdates)
 * - After successful profile switch
 *
 * The periodic update ensures the dashboard always shows the correct mode
 * even if the profile is changed from another source (e.g., CLI, direct VM access)
 *
 * @async
 * @returns {Promise<void>}
 */
async function updateSwitchButtonText() {
    const btn = document.getElementById('switchProfileBtn');
    if (!btn) return;

    try {
        // Fetch current profile from backend
        const response = await fetch('/api/bot-control/current-profile');
        const data = await response.json();
        const currentProfile = data.profile;
        const targetProfile = currentProfile === 'paper' ? 'live' : 'paper';

        // Update button text to show opposite mode with better icons
        if (targetProfile === 'live') {
            btn.innerHTML = `<span>🚀</span> Switch to LIVE`;
            btn.className = 'btn btn-profile-switch switch-to-live';
            btn.title = 'Switch to live trading mode (real money)';
        } else {
            btn.innerHTML = `<span>🧪</span> Switch to PAPER`;
            btn.className = 'btn btn-profile-switch switch-to-paper';
            btn.title = 'Switch to paper trading mode (test mode)';
        }

        // Update mode indicator badge (respecting focused bot profile)
        const effectiveMode = (CONFIG?.profile || CONFIG?.trading_mode || currentProfile || 'paper').toLowerCase();
        updateModeIndicator(_profileCache.isOffline ? 'offline' : effectiveMode);

        console.log(`[MODE-INDICATOR] Current profile: ${currentProfile}, Button shows: Switch to ${targetProfile}`);

    } catch (error) {
        console.error('[MODE-INDICATOR] Failed to fetch current profile:', error);
        // Don't show error notification - this is a background update
        // Button will retry on next periodic update
    }
}

/**
 * Handle Close Position button click.
 * Parses positionId format: "botId-symbol-bucketGroup-bucketId"
 * Posts to /api/close-position with scoped group and bucket identifier.
 */
async function handleClosePosition() {
    const btn = document.getElementById('closePositionBtn');
    if (!btn || btn.disabled) return;

    // Get selected position
    const selectedRadio = document.querySelector('input[name="selectedPosition"]:checked');
    if (!selectedRadio) {
        showNotification('Please select a position to close', 'error');
        return;
    }

    const positionId = selectedRadio.value;

    // Parse position ID: format is "botId-symbol-bucketGroup-bucketId"
    const parts = positionId.split('-');
    if (parts.length < 4) {
        showNotification('Invalid position ID format', 'error');
        return;
    }

    const botId = parseInt(parts[0], 10);
    const bucketId = parseInt(parts[parts.length - 1], 10);
    const bucketGroup = parts[parts.length - 2];
    const symbol = parts.slice(1, parts.length - 2).join('-');

    if (isNaN(botId) || isNaN(bucketId)) {
        showNotification('Invalid position ID format: non-numeric ID', 'error');
        return;
    }

    // Confirm action
    const targetSymbol = symbol || CONFIG.symbol;
    const actionText = (bucketGroup === 'downward') ? 'Buy to cover all short shares' : 'Sell all shares';
    if (!confirm(`Close the selected ${targetSymbol} position (Bucket #${bucketId} [${bucketGroup}])?\n\nThis will:\n• ${actionText} at market price\n• Close any associated orders (stop loss, profit target)\n• Buy back any sold covered calls\n\nContinue?`)) {
        return;
    }

    // Disable button during operation
    btn.disabled = true;
    btn.innerHTML = '<span>⏳</span> Closing...';

    try {
        const response = await fetch('/api/close-position', {
            method: 'POST',
            credentials: 'include',  // Send session cookie for authentication
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                client_id: botId,
                symbol: symbol,
                bucket_group: bucketGroup,
                bucket_id: bucketId,
                close_covered_calls: true
            })
        });

        const data = await response.json();

        if (response.ok && data.success) {
            showNotification(data.message || 'Position closed successfully', 'success');
            // Refresh data to show updated state
            setTimeout(() => {
                fetchInitialData();
            }, 1000);
        } else {
            throw new Error(data.detail || data.message || 'Failed to close position');
        }
    } catch (error) {
        console.error('Error closing position:', error);
        showNotification(`Error: ${error.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<span>✕</span> Close Position';
    }
}

// Global state tracking for position creation operations
let isCreatingPosition = false;
let creatingBotId = null;
let positionCommandPollTimer = null;

/**
 * Handle Create Position button click
 */
async function handleCreatePosition() {
    const btn = document.getElementById('createPositionBtn');
    if (!btn) return;

    if (isCreatingPosition) {
        showNotification('Position creation is already in progress. Please wait...', 'warning');
        return;
    }

    // Multiple concurrent positions are allowed — the engine gates new LONGs
    // on available capital, so there is no client-side one-position limit.

    // Confirm action
    if (!confirm(`Create a new LONG position for ${CONFIG.symbol}?\n\n• Buy 100 shares at current market price\n• Sell covered call immediately\n• Uses SMA crossover config (2.0x ATR target, 5% stop loss)\n\nThis will bypass all strategy checks. Continue?`)) {
        return;
    }

    const targetBotId = CONFIG.botId;
    const targetSymbol = CONFIG.symbol;

    // 1. Visual feedback: Disable button and show spinner
    isCreatingPosition = true;
    creatingBotId = targetBotId;
    btn.disabled = true;
    btn.classList.add('loading');
    btn.innerHTML = '<span class="btn-spinner"></span> Creating Position...';
    btn.title = `Creating position for ${targetSymbol}...`;

    // 2. Visual feedback: Update orders table body and status badge
    const tbody = document.getElementById('positionOrdersTableBody');
    const statusEl = document.getElementById('positionOrdersStatus');

    if (tbody) {
        tbody.dataset.lastContent = '';
        tbody.innerHTML = `
            <tr class="position-creating-loading">
                <td colspan="8">
                    <div class="position-creating-spinner-wrap">
                        <span class="section-switch-spinner"></span>
                        <div class="position-creating-text">Creating new position for <strong>${targetSymbol}</strong>...</div>
                        <div class="position-creating-subtext">Order queued (100 shares + covered call). Awaiting bot execution &amp; broker fill...</div>
                    </div>
                </td>
            </tr>
        `;
    }

    if (statusEl) {
        statusEl.innerHTML = '<span style="color: #38bdf8; font-weight: 600;">⏳ Creating position...</span>';
    }

    showPositionOperationAlert(`⏳ Submitting create position order for ${targetSymbol}...`, 'info');
    showNotification(`Submitting create position order for ${targetSymbol}...`, 'info');

    let commandStartTime = Date.now() - 5000;

    try {
        const response = await fetch('/api/create-position', {
            method: 'POST',
            credentials: 'include',  // Send session cookie for authentication
            headers: {
                'Content-Type': 'application/json',
            },
            body: JSON.stringify({
                client_id: targetBotId,
                symbol: targetSymbol
            })
        });

        const result = await response.json();

        if (response.ok && result.success) {
            if (result.command_timestamp) {
                commandStartTime = new Date(result.command_timestamp).getTime() - 2000;
            }

            console.log(`Create position command queued for ${targetSymbol} (client_id: ${targetBotId})`);
            showPositionOperationAlert(`⏳ Order queued for ${targetSymbol} (100 shares + covered call). Waiting for bot execution &amp; broker fill...`, 'info');
            showNotification(`Order queued for ${targetSymbol}. The bot will execute within 2-5 seconds.`, 'info');

            // 3. Poll for bot command outcome
            pollPositionCommandStatus(targetBotId, targetSymbol, commandStartTime);
        } else {
            const errorMsg = result.detail || result.message || 'Unknown error occurred while queuing position';
            console.error('Create position request failed:', result);
            handlePositionCreationFailure(errorMsg);
        }
    } catch (error) {
        console.error('Create position network error:', error);
        handlePositionCreationFailure(error.message || 'Network error occurred');
    }
}

/**
 * Handle failure when initiating or executing position creation
 */
function handlePositionCreationFailure(errorMsg) {
    isCreatingPosition = false;
    creatingBotId = null;

    if (positionCommandPollTimer) {
        clearInterval(positionCommandPollTimer);
        positionCommandPollTimer = null;
    }

    const btn = document.getElementById('createPositionBtn');
    if (btn) {
        btn.disabled = false;
        btn.classList.remove('loading');
        btn.innerHTML = '<span>+</span> Create Position';
        btn.title = 'Create a new position for this bot';
    }

    showNotification(`❌ Position Creation Failed:\n\n${errorMsg}`, 'error');
    showPositionOperationAlert(`❌ Position Creation Failed: ${errorMsg}`, 'danger');

    // Refresh bot data to restore previous valid state in UI
    updateBotOverview();
}

/**
 * Poll bot command status endpoint until position is created or an error/timeout occurs
 */
function pollPositionCommandStatus(botId, symbol, startTime) {
    if (positionCommandPollTimer) {
        clearInterval(positionCommandPollTimer);
    }

    let pollAttempts = 0;
    const maxAttempts = 50; // 50 * 1.5s = 75 seconds (v4.6: increased from 45s to allow for broker fills)
    let commandAcknowledged = false;
    let lastPollData = null;

    positionCommandPollTimer = setInterval(async () => {
        pollAttempts++;

        if (pollAttempts > maxAttempts) {
            clearInterval(positionCommandPollTimer);
            positionCommandPollTimer = null;
            isCreatingPosition = false;
            creatingBotId = null;

            const btn = document.getElementById('createPositionBtn');
            if (btn && CONFIG.botId === botId) {
                btn.disabled = false;
                btn.classList.remove('loading');
                btn.innerHTML = '<span>+</span> Create Position';
                btn.title = 'Create a new position for this bot';
            }

            let timeoutMsg = 'Position creation timed out waiting for bot response. The bot may be offline or delayed. Please check bot logs and status.';
            if (commandAcknowledged) {
                timeoutMsg = 'Position creation timed out: command was acknowledged by the bot, but order completion was not confirmed within 75s. The bot may have restarted or encountered a broker fill delay. Please check bot logs.';
            } else if (lastPollData && lastPollData.pending_command) {
                timeoutMsg = 'Position creation timed out: command was never picked up by the bot. The bot heartbeat thread may be offline.';
            }

            showNotification(`⚠️ ${timeoutMsg}`, 'warning');
            showPositionOperationAlert(`⚠️ ${timeoutMsg}`, 'warning');

            if (CONFIG.botId === botId) {
                updateBotOverview();
            }
            return;
        }

        try {
            const response = await fetch(`/api/bot-command-status/${botId}`, {
                credentials: 'include'
            });
            if (!response.ok) return;

            const data = await response.json();
            if (!data.success) return;
            lastPollData = data;

            // Check if bot acknowledged receipt of the command (bots #342)
            if (data.last_command_received && !commandAcknowledged) {
                const cmdReceived = data.last_command_received;
                const receivedTime = cmdReceived.received_at ? new Date(cmdReceived.received_at).getTime() : 0;
                if (receivedTime >= startTime - 5000 || (cmdReceived.command === 'create_position' && !data.pending_command)) {
                    commandAcknowledged = true;
                    showPositionOperationAlert(`⚡ Command acknowledged by bot (${symbol}) — executing in main loop and awaiting broker fill...`, 'info');
                }
            }

            // Check if active position is already detected
            if (data.has_active_position) {
                clearInterval(positionCommandPollTimer);
                positionCommandPollTimer = null;
                isCreatingPosition = false;
                creatingBotId = null;

                const btn = document.getElementById('createPositionBtn');
                if (btn && CONFIG.botId === botId) {
                    btn.classList.remove('loading');
                    btn.disabled = false;
                    btn.title = 'Create another position for this bot (subject to available capital)';
                    btn.innerHTML = '<span>+</span> Create Position';
                }

                showNotification(`✅ Position Created for ${symbol}!`, 'success');
                showPositionOperationAlert(`✅ Position Active: ${symbol} (100 shares)`, 'success', 8000);

                if (CONFIG.botId === botId) {
                    await updateBotOverview();
                    await fetchInitialData();
                }
                return;
            }

            // Check if bot document has last_command_result
            if (data.last_command_result) {
                const cmdResult = data.last_command_result;
                const resultTime = cmdResult.timestamp ? new Date(cmdResult.timestamp).getTime() : 0;

                // Ensure result corresponds to this command
                if (resultTime >= startTime) {
                    if (cmdResult.success) {
                        clearInterval(positionCommandPollTimer);
                        positionCommandPollTimer = null;
                        isCreatingPosition = false;
                        creatingBotId = null;

                        // Success!
                        const btn = document.getElementById('createPositionBtn');
                        if (btn && CONFIG.botId === botId) {
                            btn.classList.remove('loading');
                            btn.disabled = false; // More positions can be added while capital allows
                            btn.title = 'Create another position for this bot (subject to available capital)';
                            btn.innerHTML = '<span>+</span> Create Position';
                        }

                        const successDetail = cmdResult.entry_price
                            ? `Entry Price: $${cmdResult.entry_price.toFixed(2)} (Bucket ${cmdResult.bucket_group || ''}-${cmdResult.bucket_id || ''})`
                            : '';
                        const alertMsg = `Position Created Successfully! ${cmdResult.message || ''} ${successDetail}`.trim();

                        showNotification(`✅ Position Created Successfully!\n\n${cmdResult.message || ''}\n${successDetail}`.trim(), 'success');
                        showPositionOperationAlert(`✅ ${alertMsg}`, 'success', 8000);

                        // Refresh overview and all components
                        if (CONFIG.botId === botId) {
                            await updateBotOverview();
                            await fetchInitialData();
                        }
                        return;
                    } else if (cmdResult.pending_async_fill) {
                        // Order timed out synchronously at broker but bot is actively monitoring for late fill
                        showPositionOperationAlert('⏳ Broker order timed out synchronously; monitoring for late fill / active position...', 'info');
                    } else {
                        // Error reported by the trading bot!
                        clearInterval(positionCommandPollTimer);
                        positionCommandPollTimer = null;
                        isCreatingPosition = false;
                        creatingBotId = null;

                        const errorMsg = cmdResult.message || 'Bot was unable to create position';
                        handlePositionCreationFailure(errorMsg);
                        return;
                    }
                }
            }
        } catch (pollErr) {
            console.debug('Error polling bot command status (retrying):', pollErr);
        }
    }, 1500);
}

// Chart State
let activeBarRange = 100;
let allIndicatorsVisible = true;
let latestBarValues = { price: null, sma5: null, sma20: null, sma200: null, time: '' };

/**
 * Calculate simple moving average with specified period
 */
function calculateSMA(data, period) {
    const sma = [];
    for (let i = 0; i < data.length; i++) {
        if (i < period - 1) {
            sma.push(null);
        } else {
            let sum = 0;
            for (let j = 0; j < period; j++) {
                sum += data[i - j];
            }
            sma.push(Number((sum / period).toFixed(2)));
        }
    }
    return sma;
}

/**
 * Update indicator pill badge values in the chart header
 */
function updateIndicatorPillValues(price, s5, s20, s200, timeStr) {
    const pEl = document.getElementById('pillPriceVal');
    const s5El = document.getElementById('pillSma5Val');
    const s20El = document.getElementById('pillSma20Val');
    const s200El = document.getElementById('pillSma200Val');
    const tEl = document.getElementById('chartHoverTime');

    if (pEl) pEl.textContent = (price !== null && price !== undefined) ? '$' + Number(price).toFixed(2) : '--';
    if (s5El) s5El.textContent = (s5 !== null && s5 !== undefined) ? '$' + Number(s5).toFixed(2) : '--';
    if (s20El) s20El.textContent = (s20 !== null && s20 !== undefined) ? '$' + Number(s20).toFixed(2) : '--';
    if (s200El) s200El.textContent = (s200 !== null && s200 !== undefined) ? '$' + Number(s200).toFixed(2) : '--';
    if (tEl && timeStr) tEl.textContent = timeStr;
}

/**
 * Handle chart control button clicks (legacy compatibility)
 */
function handleChartButtonClick(e, index) {
    if (index === 0) {
        const masterBtn = document.getElementById('btnToggleIndicators');
        if (masterBtn) {
            masterBtn.click();
        } else {
            toggleChartIndicators(!allIndicatorsVisible);
        }
    }
}

/**
 * Toggle chart indicators (SMA lines)
 */
function toggleChartIndicators(show) {
    if (!priceChart) return;
    allIndicatorsVisible = show;

    [1, 2, 3].forEach(idx => {
        if (priceChart.data.datasets[idx]) {
            priceChart.data.datasets[idx].hidden = !show;
        }
    });

    document.querySelectorAll('.indicator-pill').forEach(pill => {
        const dsIdx = parseInt(pill.getAttribute('data-dataset'));
        if (dsIdx > 0) {
            pill.classList.toggle('dimmed', !show);
        }
    });

    const masterBtn = document.getElementById('btnToggleIndicators');
    if (masterBtn) masterBtn.classList.toggle('active', show);

    priceChart.update();
}

/**
 * Initialize interactive chart controls (pills, range buttons, master toggle)
 */
function initChartInteractiveControls() {
    // 1. Master toggle indicators button
    const masterBtn = document.getElementById('btnToggleIndicators');
    if (masterBtn) {
        masterBtn.onclick = () => {
            allIndicatorsVisible = !allIndicatorsVisible;
            masterBtn.classList.toggle('active', allIndicatorsVisible);
            [1, 2, 3].forEach(idx => {
                if (priceChart && priceChart.data.datasets[idx]) {
                    priceChart.data.datasets[idx].hidden = !allIndicatorsVisible;
                }
            });
            document.querySelectorAll('.indicator-pill').forEach(pill => {
                const dsIdx = parseInt(pill.getAttribute('data-dataset'));
                if (dsIdx > 0) {
                    pill.classList.toggle('dimmed', !allIndicatorsVisible);
                }
            });
            if (priceChart) priceChart.update();
        };
    }

    // 2. Individual indicator pills
    document.querySelectorAll('.indicator-pill').forEach(pill => {
        pill.onclick = () => {
            const dsIdx = parseInt(pill.getAttribute('data-dataset'));
            if (!priceChart || !priceChart.data.datasets[dsIdx]) return;

            const isCurrentlyHidden = priceChart.data.datasets[dsIdx].hidden;
            priceChart.data.datasets[dsIdx].hidden = !isCurrentlyHidden;
            pill.classList.toggle('dimmed', !isCurrentlyHidden);

            if (masterBtn) {
                const anySmaVisible = [1, 2, 3].some(i => !priceChart.data.datasets[i].hidden);
                masterBtn.classList.toggle('active', anySmaVisible);
                allIndicatorsVisible = anySmaVisible;
            }

            priceChart.update();
        };
    });

    // 3. Range buttons (50b, 100b, 200b)
    document.querySelectorAll('.chart-range-btn').forEach(btn => {
        btn.onclick = () => {
            document.querySelectorAll('.chart-range-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            activeBarRange = parseInt(btn.getAttribute('data-bars')) || 100;
            updateChartData(activeBarRange);
        };
    });
}

/**
 * Initialize the price chart using Chart.js with smooth aesthetics & indicators
 */
function initializeChart() {
    const canvas = document.getElementById('priceChart');
    if (!canvas) return;

    const ctx = canvas.getContext('2d');
    const gradient = ctx.createLinearGradient(0, 0, 0, 320);
    gradient.addColorStop(0, 'rgba(56, 189, 248, 0.32)');
    gradient.addColorStop(0.6, 'rgba(56, 189, 248, 0.05)');
    gradient.addColorStop(1, 'rgba(13, 17, 33, 0.0)');

    priceChart = new Chart(ctx, {
        type: 'line',
        data: {
            labels: [],
            datasets: [
                {
                    label: 'Price',
                    data: [],
                    borderColor: '#38bdf8',
                    backgroundColor: gradient,
                    borderWidth: 2.5,
                    fill: true,
                    tension: 0.35,
                    pointRadius: 0,
                    pointHoverRadius: 6,
                    pointHoverBackgroundColor: '#38bdf8',
                    pointHoverBorderColor: '#ffffff',
                    pointHoverBorderWidth: 2
                },
                {
                    label: 'SMA 5',
                    data: [],
                    borderColor: '#10b981',
                    backgroundColor: 'transparent',
                    borderWidth: 2,
                    borderDash: [5, 4],
                    fill: false,
                    tension: 0.3,
                    pointRadius: 0,
                    pointHoverRadius: 5,
                    pointHoverBackgroundColor: '#10b981',
                    pointHoverBorderColor: '#ffffff',
                    pointHoverBorderWidth: 1.5,
                    hidden: false
                },
                {
                    label: 'SMA 20',
                    data: [],
                    borderColor: '#f59e0b',
                    backgroundColor: 'transparent',
                    borderWidth: 2,
                    borderDash: [5, 4],
                    fill: false,
                    tension: 0.3,
                    pointRadius: 0,
                    pointHoverRadius: 5,
                    pointHoverBackgroundColor: '#f59e0b',
                    pointHoverBorderColor: '#ffffff',
                    pointHoverBorderWidth: 1.5,
                    hidden: false
                },
                {
                    label: 'SMA 200',
                    data: [],
                    borderColor: '#a855f7',
                    backgroundColor: 'transparent',
                    borderWidth: 2.2,
                    borderDash: [8, 5],
                    fill: false,
                    tension: 0.3,
                    pointRadius: 0,
                    pointHoverRadius: 5,
                    pointHoverBackgroundColor: '#a855f7',
                    pointHoverBorderColor: '#ffffff',
                    pointHoverBorderWidth: 1.5,
                    hidden: false
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: {
                intersect: false,
                mode: 'index'
            },
            onHover: (event, activeElements) => {
                if (activeElements && activeElements.length > 0) {
                    const idx = activeElements[0].index;
                    const p = priceChart.data.datasets[0].data[idx];
                    const s5 = priceChart.data.datasets[1].data[idx];
                    const s20 = priceChart.data.datasets[2].data[idx];
                    const s200 = priceChart.data.datasets[3].data[idx];
                    const t = priceChart.data.labels[idx];
                    updateIndicatorPillValues(p, s5, s20, s200, t);
                }
            },
            plugins: {
                legend: { display: false },
                tooltip: {
                    enabled: true,
                    backgroundColor: '#0d1326',
                    titleColor: '#f8fafc',
                    bodyColor: '#cbd5e1',
                    borderColor: 'rgba(56, 189, 248, 0.35)',
                    borderWidth: 1,
                    padding: 12,
                    cornerRadius: 8,
                    displayColors: true,
                    boxPadding: 4,
                    titleFont: { family: 'JetBrains Mono, monospace', size: 12, weight: 'bold' },
                    bodyFont: { family: 'JetBrains Mono, monospace', size: 11 },
                    callbacks: {
                        label: function(context) {
                            let label = context.dataset.label || '';
                            if (label) label += ': ';
                            if (context.parsed.y !== null && context.parsed.y !== undefined) {
                                label += '$' + context.parsed.y.toFixed(2);
                            } else {
                                label += '--';
                            }
                            return label;
                        }
                    }
                }
            },
            scales: {
                x: {
                    grid: {
                        color: 'rgba(255, 255, 255, 0.04)',
                        drawBorder: false
                    },
                    ticks: {
                        color: '#94a3b8',
                        font: { family: 'JetBrains Mono, monospace', size: 11 },
                        maxRotation: 0,
                        autoSkipPadding: 16
                    }
                },
                y: {
                    position: 'right',
                    grid: {
                        color: 'rgba(255, 255, 255, 0.04)',
                        drawBorder: false
                    },
                    ticks: {
                        color: '#94a3b8',
                        font: { family: 'JetBrains Mono, monospace', size: 11 },
                        callback: function(v) { return '$' + v.toFixed(2); },
                        padding: 8
                    },
                    beginAtZero: false
                }
            },
            animation: {
                duration: 600,
                easing: 'easeOutQuart'
            }
        }
    });

    // Reset pill values when mouse leaves canvas
    canvas.addEventListener('mouseleave', () => {
        updateIndicatorPillValues(
            latestBarValues.price,
            latestBarValues.sma5,
            latestBarValues.sma20,
            latestBarValues.sma200,
            latestBarValues.time
        );
    });

    // Initialize pill and range controls
    initChartInteractiveControls();
}

/**
 * Fetch initial data on page load
 */
async function fetchInitialData() {
    try {
        await Promise.all([
            updateBotOverview(),
            updateBotStatus(),
            updateTradesData(),
            updateTradeHistory(),  // Load trade history table
            updateLogsData(),
            updateSwitchButtonText(),  // Load current profile
            updateChartData(activeBarRange),  // Immediate smooth chart render
        ]);
    } catch (error) {
        console.error('Error fetching initial data:', error);
    }
}

/**
 * Stop all periodic update timers
 */
function stopAllTimers() {
    [updateTimer, chartTimer, tablesTimer, logsTimer].forEach(t => { if (t) clearInterval(t); });
    updateTimer = chartTimer = tablesTimer = logsTimer = null;
}

/**
 * Start periodic updates
 */
function startPeriodicUpdates() {
    // Update bot overview and position data
    updateTimer = setInterval(async () => {
        await updateBotOverview();
        await updateBotStatus();
        updateMarketClock();
    }, CONFIG.updateInterval);

    // Update chart less frequently (Alpha Vantage rate limits)
    chartTimer = setInterval(async () => {
        await updateChartData();
    }, CONFIG.chartUpdateInterval);

    // Update tables less frequently to reduce flickering
    tablesTimer = setInterval(async () => {
        const now = Date.now();
        if (now - lastUpdateTimestamps.positions > CONFIG.tablesUpdateInterval) {
            await updateTradesData();
            await updateTradeHistory();
            lastUpdateTimestamps.positions = now;
        }
        if (now - lastUpdateTimestamps.orders > CONFIG.tablesUpdateInterval) {
            updateOrdersTableDebounced();
            lastUpdateTimestamps.orders = now;
        }
    }, CONFIG.tablesUpdateInterval);

    // Update profile indicator every 10 seconds (not bot-specific, no need to track)
    setInterval(updateSwitchButtonText, 10000);

    // Update logs less frequently to reduce flickering
    logsTimer = setInterval(async () => {
        const now = Date.now();
        if (now - lastUpdateTimestamps.logs > CONFIG.logsUpdateInterval) {
            await updateLogsData();
            lastUpdateTimestamps.logs = now;
        }
    }, CONFIG.logsUpdateInterval);

    // Initial fetch for chart, trades, and logs
    updateChartData();
    updateTradesData();
    updateTradeHistory();
    updateLogsData();
}

/**
 * Start periodic update timers only (no initial fetch).
 * Call fetchInitialData() separately before this on bot switch.
 */
function startPeriodicTimers() {
    updateTimer = setInterval(async () => {
        await updateBotOverview();
        await updateBotStatus();
        updateMarketClock();
    }, CONFIG.updateInterval);

    chartTimer = setInterval(async () => {
        await updateChartData();
    }, CONFIG.chartUpdateInterval);

    tablesTimer = setInterval(async () => {
        const now = Date.now();
        if (now - lastUpdateTimestamps.positions > CONFIG.tablesUpdateInterval) {
            await updateTradesData();
            await updateTradeHistory();
            lastUpdateTimestamps.positions = now;
        }
        if (now - lastUpdateTimestamps.orders > CONFIG.tablesUpdateInterval) {
            updateOrdersTableDebounced();
            lastUpdateTimestamps.orders = now;
        }
    }, CONFIG.tablesUpdateInterval);

    setInterval(updateSwitchButtonText, 10000);

    logsTimer = setInterval(async () => {
        const now = Date.now();
        if (now - lastUpdateTimestamps.logs > CONFIG.logsUpdateInterval) {
            await updateLogsData();
            lastUpdateTimestamps.logs = now;
        }
    }, CONFIG.logsUpdateInterval);
}

/**
 * Debounced update for chart info to prevent flickering
 */
/**
 * Update chart info section (Last Price, Session Change)
 * No debouncing - updates immediately when data changes
 */
function updateChartInfoDebounced(lastPrice, sessionChange, sessionChangeClass) {
    // Ensure values are visible by updating the elements
    const lastPriceEl = document.getElementById('lastPrice');
    const sessionChangeEl = document.getElementById('sessionChange');

    if (lastPrice && lastPriceEl) {
        lastPriceEl.textContent = lastPrice;
        lastPriceEl.style.display = 'block';
        lastPriceEl.style.visibility = 'visible';
    }
    if (sessionChange && sessionChangeEl) {
        sessionChangeEl.textContent = sessionChange;
        sessionChangeEl.className = `value ${sessionChangeClass}`;
        sessionChangeEl.style.display = 'block';
        sessionChangeEl.style.visibility = 'visible';
    }
}

/**
 * Update orders table (called every 5 seconds)
 * No debouncing - relies on accurate change detection to prevent flicker
 */
function updateOrdersTableDebounced() {
    updateOrdersTable();
}

/**
 * Update market clock
 */
function updateMarketClock() {
    const now = new Date();
    const options = {
        timeZone: 'America/New_York',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false
    };
    const timeString = now.toLocaleTimeString('en-US', options);

    const clockEl = document.getElementById('marketClock');
    if (clockEl) {
        clockEl.textContent = timeString + ' ET';
    }
}

/**
 * Clear stale position data when Firestore is empty
 */
function clearStalePositionData() {
    console.warn('Firestore data is empty - clearing stale browser cache');

    // Clear position display
    const posSymbol = document.getElementById('posSymbol');
    const posQuantity = document.getElementById('posQuantity');
    const posAvgPrice = document.getElementById('posAvgPrice');
    const posMarkPrice = document.getElementById('posMarkPrice');
    const posUnrealizedPnl = document.getElementById('posUnrealizedPnl');
    const posPnlPercent = document.getElementById('posPnlPercent');

    if (posSymbol) posSymbol.textContent = CONFIG.symbol || 'N/A';
    if (posQuantity) posQuantity.textContent = '--';
    if (posAvgPrice) posAvgPrice.textContent = '--';
    if (posMarkPrice) posMarkPrice.textContent = '--';
    if (posUnrealizedPnl) {
        posUnrealizedPnl.textContent = '$0.00';
        posUnrealizedPnl.className = 'value';
    }
    if (posPnlPercent) {
        posPnlPercent.textContent = '0.00%';
        posPnlPercent.className = 'value';
    }

    // Clear position status
    const positionStatus = document.getElementById('positionStatus');
    if (positionStatus) {
        positionStatus.textContent = 'No Position';
        positionStatus.className = 'position-status';
    }

    // Clear positions & orders table
    const tbody = document.getElementById('positionOrdersTableBody');
    if (tbody) {
        tbody.innerHTML = '<tr><td colspan="8" style="text-align: center; padding: 20px; color: #a0aec0;">No active position</td></tr>';
        tbody.dataset.lastContent = JSON.stringify({ hasPosition: false });
    }
    const ordersStatus = document.getElementById('positionOrdersStatus');
    if (ordersStatus) {
        ordersStatus.textContent = 'No active position';
    }

    const createBtn = document.getElementById('createPositionBtn');
    if (createBtn && !isCreatingPosition) {
        createBtn.disabled = false;
        createBtn.classList.remove('loading');
        createBtn.innerHTML = '<span>+</span> Create Position';
        createBtn.title = 'Create a new position for this bot';
    }

    // Clear global bot data cache
    window.latestBotData = null;
}

/**
 * Update bot overview data (position, performance, health)
 */
async function updateBotOverview() {
    // Check config readiness
    if (!configReady) {
        Logger.warn('BotFocus', 'Config not ready, skipping bot overview update');
        return;
    }

    try {
        const response = await fetch(CONFIG.apiEndpoints.botOverview, {
            credentials: 'include'
        });

        if (response.status === 401) {
            handleSessionExpired();
            return;
        }

        if (!response.ok) {
            throw new Error(`HTTP ${response.status}: ${response.statusText}`);
        }

        const data = await response.json();

        const botKey = `bot${CONFIG.botId}`;
        const botData = data[botKey];  // Fixed: data is the direct bot data, not nested under 'data'

        if (!botData) {
            Logger.warn('BotFocus', `No bot data found for bot ${CONFIG.botId}`);
            // Clear stale data when Firestore returns empty
            clearStalePositionData();
            completeSectionSwitchLoading('orders');
            completeSectionSwitchLoading('position');
            return;
        }

        // Get current price from multiple sources
        // Priority: 1) botData.currentPrice, 2) active bucket currentPrice, 3) sma5 from bot-status
        let currentPrice = botData.currentPrice;

        // Check any bucket payload for current price if not in botData
        if (!currentPrice) {
            const pricedBucket = getAllBuckets(botData).find(b => b.currentPrice);
            if (pricedBucket) currentPrice = pricedBucket.currentPrice;
        }

        // Store current price in botData for other functions
        botData.currentPrice = currentPrice;

        // Update strategy display
        if (botData.strategy) {
            const strategyDisplay = botData.strategy === 'sma_crossover'
                ? 'SMA 5/20 Crossover'
                : 'Momentum';
            updateElement('botStrategy', strategyDisplay);
            // Store strategy globally for log filtering
            window.activeStrategy = botData.strategy;
        }

        // Update current price display - ALWAYS update even if no position
        // Use SMA5 as fallback if no currentPrice available
        const displayPrice = currentPrice || window.latestBotData?.sma5 || null;

        if (displayPrice) {
            // Get reference price for session change calculation
            // Priority: 1) active position entry price, 2) yesterday's close, 3) current price as baseline
            const activeBucket = getActiveBucket(botData);
            const referencePrice = activeBucket?.entryPrice || displayPrice;

            const sessionChange = displayPrice - referencePrice;
            const sessionChangePct = (sessionChange / referencePrice) * 100;
            const changeClass = sessionChange >= 0 ? 'positive' : 'negative';
            const changeSign = sessionChange >= 0 ? '+' : '';

            updateChartInfoDebounced(
                `$${displayPrice.toFixed(2)}`,
                `${changeSign}${sessionChangePct.toFixed(2)}%`,
                changeClass
            );
        } else {
            // No price data available - show placeholders
            updateChartInfoDebounced('--', '--', '');
        }

        // Update position data with debouncing
        updatePositionData(botData);

        // Update SMA values
        updateSMAStatus(botData);

        // Store botData globally for tables
        window.latestBotData = botData;

        // Update merged position/orders table (replaces separate position and orders tables)
        updatePositionOrdersTable(botData);

        completeSectionSwitchLoading('orders');
        completeSectionSwitchLoading('position');

    } catch (error) {
        completeSectionSwitchLoading('orders', true);
        completeSectionSwitchLoading('position', true);
        console.error('Error updating bot overview:', error);

        const tbody = document.getElementById('positionOrdersTableBody');
        if (tbody && tbody.querySelector('.table-switch-loading')) {
            tbody.innerHTML = `<tr><td colspan="8" style="text-align: center; padding: 20px; color: #f56565;">⚠️ Unable to load position data: ${error.message}</td></tr>`;
            tbody.dataset.lastContent = '';
        }
        const ordersStatus = document.getElementById('positionOrdersStatus');
        if (ordersStatus && ordersStatus.textContent && ordersStatus.textContent.startsWith('Loading')) {
            ordersStatus.textContent = 'Error loading orders';
        }
    }
}

// Cache for capital data (refreshed less frequently than bot status)
let capitalCache = {
    value: null,
    timestamp: 0,
    ttl: 60000 // 60 seconds cache
};

/**
 * Fetch capital configuration from bot-overview
 * Cached to avoid excessive API calls
 */
async function fetchCapitalConfig() {
    const now = Date.now();

    // Return cached value if still valid
    if (capitalCache.value !== null && (now - capitalCache.timestamp) < capitalCache.ttl) {
        return capitalCache.value;
    }

    try {
        const response = await fetch('/api/bot-overview', {
            credentials: 'include'
        });
        const data = await response.json();

        // Extract capital for current bot (bot3 for IWM)
        const botKey = `bot${CONFIG.botId}`;
        const botData = data[botKey] || {};
        const capital = botData.capital_per_bucket_long || 5000; // Fallback to 5000

        // Update cache
        capitalCache.value = capital;
        capitalCache.timestamp = now;

        return capital;
    } catch (error) {
        console.error('Failed to fetch capital config:', error);
        // Return cached value or fallback
        return capitalCache.value || 5000;
    }
}

/**
 * Update bot health and status metrics
 */
async function updateBotStatus() {
    try {
        const startTime = Date.now();
        const response = await fetch(`/api/bot-status/${CONFIG.symbol}`, {
            credentials: 'include'
        });

        if (response.status === 401) {
            handleSessionExpired();
            return;
        }

        if (!response.ok) {
            throw new Error(`HTTP ${response.status}: ${response.statusText}`);
        }

        const apiLatency = Date.now() - startTime;

        const data = await response.json();

        // Update API Latency
        updateElement('apiLatency', `${apiLatency} ms`);

        // Update Broker Connection
        const brokerConnected = data.broker_connected && data.is_trading;
        const connStatusEl = document.getElementById('brokerConnection');
        if (connStatusEl) {
            const dot = connStatusEl.querySelector('.status-dot');
            if (brokerConnected) {
                connStatusEl.innerHTML = '<span class="status-dot" style="background-color: #48bb78;"></span> Connected';
            } else {
                connStatusEl.innerHTML = '<span class="status-dot" style="background-color: #f56565;"></span> Disconnected';
            }
        }

        // Update Data Feed (based on market status)
        const marketStatus = data.market_status || 'unknown';
        updateElement('dataFeed', marketStatus === 'open' ? 'Live' : 'Closed');

        // Update Heartbeat
        // Update Heartbeat (bot health indicator next to clock)
        if (data.heartbeat_age_seconds !== null && data.heartbeat_age_seconds < 30) {
            updateElement('heartbeat', '✓'); // Bot is healthy (< 30s)
        } else if (data.heartbeat_age_seconds !== null) {
            updateElement('heartbeat', `${Math.round(data.heartbeat_age_seconds)}s`); // Show age if stale
        } else {
            updateElement('heartbeat', '--');
        }

        // Update Last Signal
        if (data.last_heartbeat) {
            const lastSignalTime = new Date(data.last_heartbeat);
            const now = new Date();
            const diffSeconds = Math.floor((now - lastSignalTime) / 1000);
            updateElement('lastSignal', formatTimeSince(diffSeconds));
        } else {
            updateElement('lastSignal', '--');
        }

        // #228: strategy-switch manage-only + shadow banners (bots heartbeat fields)
        const mismatchBanner = document.getElementById('strategyMismatchBanner');
        if (mismatchBanner) {
            if (data.strategy_mismatch_block) {
                const stamp = data.strategy_mismatch_stamp || {};
                const detailEl = document.getElementById('strategyMismatchDetail');
                if (detailEl) {
                    detailEl.textContent = `State written by ${stamp.strategy_name || '?'} v${stamp.strategy_version ?? '?'}; selected ${data.strategy_name || '?'} v${data.strategy_version ?? '?'}. Resolve the switch (flatten/ack) and restart off-hours — exits keep running, new entries (incl. manual) are refused.`;
                }
                mismatchBanner.style.display = '';
            } else {
                mismatchBanner.style.display = 'none';
            }
        }
        const shadowBanner = document.getElementById('strategyShadowBanner');
        if (shadowBanner) {
            shadowBanner.style.display = data.strategy_shadow_only ? '' : 'none';
        }

        // Update Risk Controls in top bar
        // Fetch capital from bot-overview (cached with 60s TTL)
        const capitalPerBucket = await fetchCapitalConfig();

        // Daily Loss Limit: 5% of capital per bucket
        const dailyLossLimit = capitalPerBucket > 0 ? -(capitalPerBucket * 0.05) : null;
        const dailyLossEl = document.getElementById('topDailyLossLimit');
        if (dailyLossEl) {
            dailyLossEl.textContent = dailyLossLimit !== null
                ? `-$${Math.abs(dailyLossLimit).toLocaleString('en-US', {maximumFractionDigits: 0})}`
                : '--';
        }

        // Max Drawdown: 5% threshold
        const maxDrawdown = dailyLossLimit; // Same as daily loss limit
        const maxDrawdownPct = 5;
        const maxDrawdownEl = document.getElementById('topMaxDrawdown');
        if (maxDrawdownEl) {
            maxDrawdownEl.textContent = maxDrawdown !== null
                ? `-$${Math.abs(maxDrawdown).toLocaleString('en-US', {maximumFractionDigits: 0})} (${maxDrawdownPct}%)`
                : '-- (--)';
        }

        // Exposure: Calculate from active buckets and capital
        const activeBuckets = data.active_buckets || 0;
        const exposure = activeBuckets > 0 ? Math.abs(activeBuckets * capitalPerBucket) : 0;
        const exposureEl = document.getElementById('topExposure');
        if (exposureEl) {
            exposureEl.textContent = `$${exposure.toLocaleString('en-US', {maximumFractionDigits: 0})}`;
        }

        // Margin Used: Paper trading uses 0% margin
        const marginUsedEl = document.getElementById('topMarginUsed');
        if (marginUsedEl) {
            marginUsedEl.textContent = '0%';
        }

        // Kill Switch: Shows whether bot is actively trading
        const topKillSwitchEl = document.getElementById('topKillSwitch');
        if (topKillSwitchEl && data.is_trading !== undefined && data.is_trading !== null) {
            const isArmed = data.is_trading;
            topKillSwitchEl.innerHTML = isArmed
                ? '<span class="status-dot" style="background-color: #48bb78;"></span> Armed'
                : '<span class="status-dot" style="background-color: #f56565;"></span> Triggered';
        }

        // Sync Pause/Resume button state based on fleet-wide trading status
        // (do not let a single offline/unstarted bot flip the fleet button to Resume All Bots)
        const pauseBotBtn = document.getElementById('pauseBotBtn');
        const isFleetPaused = localStorage.getItem('fleetPaused') === 'true';
        const isTrading = data.is_trading === true;
        const isBotActive = isTrading && !isFleetPaused && !(CONFIG && CONFIG.isPaused);
        const anyOtherBotActive = !!(window._lastBotsData && Array.isArray(window._lastBotsData.activeBots) &&
            window._lastBotsData.activeBots.some(b =>
                b.client_id !== (CONFIG && CONFIG.botId) &&
                (b.status === 'active' || b.is_trading === true)
            ));

        if (pauseBotBtn && !pauseBotBtn.disabled && data.is_trading !== undefined) {
            if (!isFleetPaused && (isTrading || anyOtherBotActive)) {
                pauseBotBtn.classList.remove('paused');
                pauseBotBtn.classList.add('btn-danger');
                pauseBotBtn.innerHTML = '<span>⏸</span> Pause All Bots';
            } else {
                pauseBotBtn.classList.add('paused');
                pauseBotBtn.classList.remove('btn-danger');
                pauseBotBtn.innerHTML = '<span>▶</span> Resume All Bots';
            }
        }

        // Sync header bot indicator dot, pill, and dropdown options with trading status
        if (data.is_trading !== undefined || data.error) {
            let derivedStatus = 'active';
            if (CONFIG && CONFIG.enabled === false) {
                derivedStatus = 'disabled';
            } else if (data.heartbeat_age_seconds !== null && data.heartbeat_age_seconds > 300) {
                derivedStatus = 'offline';
            } else if (data.broker_connected === false && !data.is_trading) {
                derivedStatus = 'offline';
            } else if (!isTrading || isFleetPaused) {
                derivedStatus = 'paused';
            }
            if (CONFIG) {
                CONFIG.status = derivedStatus;
            }
            syncBotStatusUI(CONFIG ? CONFIG.botId : null, isBotActive, isFleetPaused, derivedStatus);
        }

        // Update Macro State & VIX Level
        const topMacroStateEl = document.getElementById('topMacroState');
        if (topMacroStateEl) {
            const macroState = data.macro_state || 'NORMAL';
            const macroIcons = {
                'NORMAL': '🌐 NORMAL',
                'MODERATE_STRESS': '⚡ MODERATE',
                'HIGH_STRESS': '🔥 HIGH STRESS',
                'EVENT_FREEZE': '🚨 FREEZE'
            };
            topMacroStateEl.textContent = macroIcons[macroState] || `🌐 ${macroState}`;
        }
        const topVixLevelEl = document.getElementById('topVixLevel');
        if (topVixLevelEl) {
            const vix = (data.vix_level !== undefined && data.vix_level !== null) ? data.vix_level : 14.0;
            topVixLevelEl.textContent = vix.toFixed(1);
        }


        // Update SMA Crossover Status (new data from bot)
        if (data.sma5 !== null && data.sma5 !== undefined) {
            updateElement('sma5', `$${data.sma5.toFixed(2)}`);
        }
        if (data.sma20 !== null && data.sma20 !== undefined) {
            updateElement('sma20', `$${data.sma20.toFixed(2)}`);
        }
        const activeBucketForSlope = typeof getActiveBucket === 'function' ? getActiveBucket(window.latestBotData || {}) : null;
        const sma20SlopeVal = (data.sma20_slope !== null && data.sma20_slope !== undefined)
            ? data.sma20_slope
            : (activeBucketForSlope?.sma20Slope !== undefined ? activeBucketForSlope.sma20Slope : null);
        if (sma20SlopeVal !== null && sma20SlopeVal !== undefined) {
            const slopeSign = sma20SlopeVal >= 0 ? '+' : '';
            const slopeColor = sma20SlopeVal >= 0 ? '#48bb78' : '#f56565';
            const slopeEl = document.getElementById('sma20Slope');
            if (slopeEl) {
                slopeEl.textContent = `${slopeSign}${sma20SlopeVal.toFixed(2)}%`;
                slopeEl.style.color = slopeColor;
            }
        }
        if (data.sma200 !== null && data.sma200 !== undefined) {
            updateElement('sma200', `$${data.sma200.toFixed(2)}`);
        }
        if (data.sma_spread_pct !== null && data.sma_spread_pct !== undefined) {
            const spreadColor = data.sma_spread_pct > 0 ? '#48bb78' : '#f56565';
            const spreadEl = document.getElementById('smaSpread');
            if (spreadEl) {
                spreadEl.textContent = `${data.sma_spread_pct > 0 ? '+' : ''}${data.sma_spread_pct.toFixed(2)}%`;
                spreadEl.style.color = spreadColor;
            }
        }
        if (data.sma_signal) {
            const signalEl = document.getElementById('strategySignal');
            if (signalEl) {
                signalEl.textContent = data.sma_signal;
                if (data.sma_signal === 'LONG') {
                    signalEl.style.color = '#48bb78';
                } else if (data.sma_signal === 'SHORT') {
                    signalEl.style.color = '#f56565';
                } else {
                    signalEl.style.color = '#a0aec0';
                }
            }
        }

        // Update crossover confirmation status (NEW)
        if (data.crossover_confirmation !== undefined && data.crossover_confirmation !== null) {
            updateElement('tickConfirmation', data.crossover_confirmation);
        } else if (data.tick_age_seconds !== undefined && data.tick_age_seconds !== null && data.tick_age_seconds > 60) {
            // #706 Item 4: no active crossover but the tick stream is stale —
            // distinguish a dead stream from a quiet market.
            updateElement('tickConfirmation', `NO TICK — stale ${Math.round(data.tick_age_seconds)}s`);
        } else {
            updateElement('tickConfirmation', 'N/A');
        }

        // Update last crossover timestamp (NEW)
        if (data.last_crossover) {
            try {
                const crossoverDate = new Date(data.last_crossover);
                const now = new Date();
                const diffMs = now - crossoverDate;
                const diffMinutes = Math.floor(diffMs / 60000);
                const diffHours = Math.floor(diffMs / 3600000);

                let displayTime;
                if (diffMinutes < 60) {
                    displayTime = `${diffMinutes}m ago`;
                } else if (diffHours < 24) {
                    displayTime = `${diffHours}h ago`;
                } else {
                    displayTime = crossoverDate.toLocaleString('en-US', {
                        month: 'short',
                        day: 'numeric',
                        hour: '2-digit',
                        minute: '2-digit',
                        hour12: false
                    });
                }
                updateElement('lastCrossover', displayTime);
            } catch (e) {
                console.error('Error parsing last_crossover timestamp:', e);
                updateElement('lastCrossover', 'N/A');
            }
        } else {
            updateElement('lastCrossover', 'N/A');
        }

        // Update entry funnel telemetry (Issue #90)
        const entryFunnelEl = document.getElementById('entryFunnel');
        const entryFunnelSubtextEl = document.getElementById('entryFunnelSubtext');
        const entryFunnelItem = document.getElementById('entryFunnelItem');

        if (data.entry_funnel && typeof data.entry_funnel === 'object') {
            const ef = data.entry_funnel;
            const queued = ef.queued || 0;
            const filled = ef.filled || 0;
            // #706 Item 4: snapshot() emits drops/drops_total (legacy dropped kept as fallback)
            const dropped = ef.drops_total !== undefined ? ef.drops_total : (ef.dropped !== undefined ? ef.dropped : (queued - filled));
            const preQueueDrops = ef.pre_queue_drops || {};
            const preQueueTotal = ef.pre_queue_drops_total !== undefined ? ef.pre_queue_drops_total : Object.values(preQueueDrops).reduce((a, b) => a + b, 0);
            const fillRate = ef.fill_rate_pct !== undefined ? ef.fill_rate_pct : (queued > 0 ? ((filled / queued) * 100).toFixed(1) : 0);

            if (entryFunnelEl) {
                if (queued > 0) {
                    entryFunnelEl.textContent = `${filled}/${queued} (${fillRate}%)`;
                    if (fillRate >= 80) {
                        entryFunnelEl.style.color = '#48bb78';
                    } else if (fillRate >= 50) {
                        entryFunnelEl.style.color = '#ecc94b';
                    } else {
                        entryFunnelEl.style.color = '#e2e8f0';
                    }
                } else {
                    entryFunnelEl.textContent = '0 / 0';
                    entryFunnelEl.style.color = '#a0aec0';
                }
            }

            if (entryFunnelSubtextEl) {
                if (dropped > 0) {
                    const dropReasons = ef.drops || ef.drop_reasons || {};
                    let topReason = '';
                    let topCount = 0;
                    for (const [r, count] of Object.entries(dropReasons)) {
                        if (count > topCount) {
                            topCount = count;
                            topReason = r;
                        }
                    }
                    const formattedReason = topReason ? topReason.replace(/_/g, ' ') : 'other';
                    entryFunnelSubtextEl.textContent = `${dropped} drop${dropped !== 1 ? 's' : ''} (${formattedReason}: ${topCount})`;
                } else if (preQueueTotal > 0) {
                    // #706 Item 4: signals died pre-queue (e.g. crossover_expired
                    // unconfirmed during a tick outage) — previously rendered as
                    // an indistinguishable "0 drops" quiet day.
                    let topReason = '';
                    let topCount = 0;
                    for (const [r, count] of Object.entries(preQueueDrops)) {
                        if (count > topCount) {
                            topCount = count;
                            topReason = r;
                        }
                    }
                    const formattedReason = topReason ? topReason.replace(/_/g, ' ') : 'other';
                    entryFunnelSubtextEl.textContent = `${preQueueTotal} pre-queue blocked (${formattedReason}: ${topCount})`;
                } else {
                    entryFunnelSubtextEl.textContent = '0 drops';
                }
            }

            if (entryFunnelItem) {
                const dropReasons = ef.drops || ef.drop_reasons || {};
                const reasonBreakdown = Object.entries(dropReasons)
                    .filter(([_, c]) => c > 0)
                    .map(([r, c]) => `${r.replace(/_/g, ' ')}: ${c}`)
                    .join('\n• ');
                const preQueueBreakdown = Object.entries(preQueueDrops)
                    .filter(([_, c]) => c > 0)
                    .map(([r, c]) => `${r.replace(/_/g, ' ')}: ${c}`)
                    .join('\n• ');

                const tooltip = `Confirm-to-Fill Funnel:\n` +
                    `• Candidates: ${ef.candidates !== undefined ? ef.candidates : '?'}\n` +
                    `• Queued: ${queued}\n` +
                    `• Filled: ${filled} (${fillRate}%)\n` +
                    `• Dropped: ${dropped}\n` +
                    (reasonBreakdown ? `Drop breakdown:\n• ${reasonBreakdown}\n` : '') +
                    (preQueueTotal > 0 ? `• Pre-queue blocked: ${preQueueTotal}\n` : '') +
                    (preQueueBreakdown ? `Pre-queue breakdown:\n• ${preQueueBreakdown}\n` : '') +
                    (ef.still_open !== undefined ? `• Still open: ${ef.still_open}\n` : '') +
                    `Invariant: ${(ef.is_balanced !== undefined ? ef.is_balanced : ef.invariant_holds !== false) ? 'Valid (queued == filled + drops)' : 'VIOLATION'}`;
                entryFunnelItem.title = tooltip;
            }
        } else {
            if (entryFunnelEl) {
                entryFunnelEl.textContent = 'N/A';
                entryFunnelEl.style.color = '#a0aec0';
            }
            if (entryFunnelSubtextEl) {
                entryFunnelSubtextEl.textContent = '';
            }
            if (entryFunnelItem) {
                entryFunnelItem.title = 'No entry funnel telemetry recorded yet';
            }
        }

        // Update Last Price and Session Change if not already set from bot-overview
        // Use SMA5 as a reliable proxy for current price
        const lastPriceEl = document.getElementById('lastPrice');
        const sessionChangeEl = document.getElementById('sessionChange');

        if (data.sma5 && lastPriceEl && sessionChangeEl) {
            // Only update if showing placeholder or stale data
            if (lastPriceEl.textContent === '--' || lastPriceEl.textContent === '') {
                updateChartInfoDebounced(
                    `$${data.sma5.toFixed(2)}`,
                    `0.00%`,  // Default to 0% if no reference price
                    ''
                );
            }
        }

        // Store latest bot data for other functions
        window.latestBotData = data;

        // Orders table updated separately to reduce calls

        completeSectionSwitchLoading('health');
        completeSectionSwitchLoading('strategy');

    } catch (error) {
        completeSectionSwitchLoading('health', true);
        completeSectionSwitchLoading('strategy', true);
        console.error('Error updating bot status:', error);
    }
}

/**
 * Update position data
 */
/**
 * #194/#195: mark provenance determines how much confidence a displayed
 * option P&L deserves. Prefer the label published by the bots; fall back to
 * the raw basis for older Firestore documents that predate the new field.
 */
function getOptionMarkConfidence(bucket) {
    if (!bucket) return 'UNMARKED';
    const published = String(bucket.optionPnlConfidence || '').toUpperCase();
    if (['LIVE', 'STALE', 'MODEL', 'UNMARKED'].includes(published)) return published;

    const basis = String(bucket.optionMtmBasis || '').toUpperCase();
    if (basis === 'BROKER_MID') return bucket.optionMtmStale === true ? 'STALE' : 'LIVE';
    if (basis === 'STALE_BROKER_MID') return 'STALE';
    if (basis === 'BLACK_SCHOLES' || basis === 'INTRINSIC_FALLBACK') return 'MODEL';
    return 'UNMARKED';
}

/** A short, colour-coded tag so a stale/model mark is never read as a quote. */
function optionConfidenceTag(confidence) {
    if (confidence === 'LIVE') {
        return '<span style="font-size:0.75em; color:#48bb78; font-weight:600;" title="Fresh broker mid mark">[Broker]</span>';
    }
    if (confidence === 'STALE') {
        return '<span style="font-size:0.75em; color:#dd6b20; font-weight:700;" title="Cached broker mid — not a fresh quote; confirm before trading on this number">[Stale]</span>';
    }
    if (confidence === 'MODEL') {
        return '<span style="font-size:0.75em; color:#9f7aea; font-weight:700;" title="Model estimate, not a market quote — do not treat as realised P&L">[Estimate]</span>';
    }
    return '';
}

function updatePositionData(botData) {
    const activeBuckets = typeof getActiveBuckets === 'function' ? getActiveBuckets(botData) : [];
    let activeBucket = activeBuckets.length > 0 ? activeBuckets[0] : null;

    if (!activeBucket) {
        // Partially-written bucket (e.g. entry without quantity) — normalize
        // it the same way as fully active buckets, without a fixed id range.
        activeBucket = getAllBuckets(botData).find(b => b.entryPrice) || null;
    }

    if (activeBucket) {
        // Position is active
        const side = (activeBucket.side || 'long').toUpperCase();
        let statusText = `${side} ACTIVE`;
        if (activeBuckets.length > 1) {
            statusText = `${activeBuckets.length} ${side} POSITIONS (B#${activeBuckets.map(b => b.bucketNumber).join(', B#')})`;
        } else if (activeBucket.residenceActive) {
            statusText = `${side} ACTIVE 🏡 RESIDENCE`;
        }
        // Aggregate across ALL active buckets: the tile previously showed
        // first-bucket avg/P&L alongside total quantity (#818 follow-up).
        const _aggQtyOf = (b) => b.quantity || 100;
        const _totalQtyAll = activeBuckets.reduce((s, b) => s + _aggQtyOf(b), 0);
        const _weightedAvgPrice = _totalQtyAll > 0
            ? activeBuckets.reduce((s, b) => s + (b.entryPrice || 0) * _aggQtyOf(b), 0) / _totalQtyAll
            : activeBucket.entryPrice;
        updateElement('positionStatus', statusText, 'position-status');
        updateElement('posAvgPrice', `$${_weightedAvgPrice.toFixed(2)}`);

        // Use actual current price from bot (updated every 5 seconds)
        const currentPrice = activeBucket.currentPrice || botData.currentPrice || activeBucket.entryPrice;
        updateElement('posMarkPrice', `$${currentPrice.toFixed(2)}`);

        // Use actual quantity and P&L from bot (if available)
        const quantity = activeBucket.quantity || 100; // Default to 100 if not provided

        // Sum unrealized P&L across ALL active buckets. The bot's
        // unrealizedPnL is ALREADY the combined stock+option figure
        // (PositionPnLCalculator exclusive formula, expense-scaled) —
        // do NOT add a JS-computed option gain on top: that double-counts
        // the option leg and, when MTM is the 0 sentinel (unmarked),
        // credits the full premium (2026-12-21 IWM tile: +$25.95 vs -0.03%).
        let stockUnrealizedPnl = 0;
        let totalInvestment = 0;
        for (const b of activeBuckets) {
            const bQty = b.quantity || 100;
            const bMark = b.currentPrice || currentPrice;
            stockUnrealizedPnl += (b.unrealizedPnL != null)
                ? b.unrealizedPnL
                : (bMark - b.entryPrice) * bQty;
            totalInvestment += b.entryPrice * bQty;
        }
        const totalUnrealizedPnl = stockUnrealizedPnl;
        // % from the same total as $ above so signs can never disagree
        // (the bot's unrealizedPnLPct is pre-expense combined; mixing it
        // with a JS-augmented $ total produced gain $ with loss %).
        const pnlPercent = totalInvestment > 0 ? (totalUnrealizedPnl / totalInvestment) * 100 : 0;

        // Format with explicit sign and indicator arrow. #194/#195: if the
        // option leg is contributing a stale or modelled mark, say so on the
        // headline number instead of presenting it with broker-like certainty.
        const pnlSign = totalUnrealizedPnl >= 0 ? '+' : '-';
        const pnlIndicator = totalUnrealizedPnl >= 0 ? '↑' : '↓';
        const pnlLabel = totalUnrealizedPnl >= 0 ? 'GAIN' : 'LOSS';
        const _optConfBucket = activeBuckets.find(b => b.optionSold && b.optionCurrentValue != null && b.optionCurrentValue > 0) || activeBucket;
        const optionConfidence = getOptionMarkConfidence(_optConfBucket);
        const confidenceSuffix = (_optConfBucket.optionSold && _optConfBucket.optionCurrentValue > 0 &&
                (optionConfidence === 'STALE' || optionConfidence === 'MODEL'))
            ? ` (${optionConfidence === 'MODEL' ? 'estimate' : 'stale mark'})`
            : '';

        updateElement('posUnrealizedPnl',
            `${pnlIndicator} ${pnlSign}$${Math.abs(totalUnrealizedPnl).toFixed(2)} ${pnlLabel}${confidenceSuffix}`,
            totalUnrealizedPnl >= 0 ? 'positive' : 'negative');
        updateElement('posPnlPercent', formatPercent(pnlPercent), pnlPercent >= 0 ? 'positive' : 'negative');

        // Use actual stop loss and target from bot (if available), handling side (long vs short)
        const isShort = activeBucket.side && activeBucket.side.toLowerCase() === 'short';
        const stopLoss = activeBucket.stopLossPrice || (isShort ? activeBucket.entryPrice * 1.05 : activeBucket.entryPrice * 0.95);
        const target = activeBucket.profitTargetPrice || (isShort ? activeBucket.entryPrice * 0.975 : activeBucket.entryPrice * 1.025);

        const isBreakEvenLocked = activeBucket.break_even_locked || (isShort ? stopLoss <= activeBucket.entryPrice : stopLoss >= activeBucket.entryPrice);
        let slLabel = `$${stopLoss.toFixed(2)}`;
        if (activeBucket.tieredProfitLocked || activeBucket.breakEvenStage === 'profit_floor') {
            slLabel = `💰 $${stopLoss.toFixed(2)} (+1.0R Floor)`;
        } else if (activeBucket.breakEvenStage === 'cost_basis') {
            slLabel = `🔒 $${stopLoss.toFixed(2)} (Scratch Lock)`;
        } else if (activeBucket.breakEvenStage === 'buffer') {
            slLabel = `🛡️ $${stopLoss.toFixed(2)} (Buffer Lock)`;
        } else if (isBreakEvenLocked) {
            slLabel = `🔒 $${stopLoss.toFixed(2)} (Break-Even)`;
        }
        updateElement('posStopLoss', slLabel);
        updateElement('posTarget', `$${target.toFixed(2)}`);


        // Update quantity display (if element exists)
        if (document.getElementById('posQuantity')) {
            let qtyDisplay = quantity.toFixed(0);
            if (activeBucket.pyramidExecuted) {
                qtyDisplay += ` (📈 +${activeBucket.pyramidAddQuantity || 50})`;
            }
            if (activeBuckets.length > 1) {
                const totalQty = activeBuckets.reduce((sum, b) => sum + (b.quantity || 0), 0);
                qtyDisplay = `${totalQty} (${activeBuckets.map(b => `${b.quantity || 100} [B#${b.bucketNumber}]`).join(' + ')})`;
            }
            updateElement('posQuantity', qtyDisplay);
        }
    } else {
        // No active position
        updateElement('positionStatus', 'No Position', 'position-status');
        updateElement('posAvgPrice', '-');
        updateElement('posMarkPrice', '-');
        updateElement('posUnrealizedPnl', '$0.00');
        updateElement('posPnlPercent', '0.00%');
        updateElement('posStopLoss', '-');
        updateElement('posTarget', '-');
        if (document.getElementById('posQuantity')) {
            updateElement('posQuantity', '--');
        }
    }
}

/**
 * Update SMA status
 */
function updateSMAStatus(botData) {
    // Update Bot Signal based on crossover signal from bot
    if (botData.sma_signal) {
        const signal = botData.sma_signal; // "LONG" or "SHORT"
        const signalClass = signal === 'LONG' ? 'positive' : signal === 'SHORT' ? 'negative' : '';
        updateElement('botSignal', signal, signalClass);
    } else if (botData.sma5 && botData.sma20) {
        // Fallback: Calculate signal from SMA values if sma_signal is not available
        const signal = botData.sma5 > botData.sma20 ? 'LONG' : 'SHORT';
        const signalClass = signal === 'LONG' ? 'positive' : 'negative';
        updateElement('botSignal', signal, signalClass);
    } else {
        updateElement('botSignal', '--');
    }

    // Update Market Regime (read from bot_overview data)
    // Regime is stored in bot_overview, not bot_status
    const regime = botData.regime || null;
    if (regime) {
        const regimeEl = document.getElementById('marketRegime');
        if (regimeEl) {
            regimeEl.textContent = regime;  // "BULL", "BEAR", "NEUTRAL"

            // Color-code regime to match Bot Signal styling
            if (regime === 'BULL') {
                regimeEl.className = 'value positive';
            } else if (regime === 'BEAR') {
                regimeEl.className = 'value negative';
            } else {
                regimeEl.className = 'value';
            }
        }
    } else {
        // No regime data available
        const regimeEl = document.getElementById('marketRegime');
        if (regimeEl) {
            regimeEl.textContent = '--';
            regimeEl.className = 'value';
        }
    }
}

/**
 * Update trades data for performance metrics
 * Now uses lightweight /api/bot-metrics endpoint instead of fetching full trade history
 */
async function updateTradesData() {
    try {
        // Use new lightweight metrics endpoint - reduces bandwidth by 99.96%
        const response = await fetch(`/api/bot-metrics/${CONFIG.botId}?days=90`, {
            credentials: 'include'
        });

        if (response.status === 401) {
            handleSessionExpired();
            return;
        }

        if (!response.ok) throw new Error('Failed to fetch metrics');

        const metrics = await response.json();

        // Update performance metrics display
        updateElement('todayPnl', formatCurrency(metrics.today_pnl), metrics.today_pnl >= 0 ? 'positive' : 'negative');
        updateElement('netPnl', formatCurrency(metrics.net_pnl), metrics.net_pnl >= 0 ? 'positive' : 'negative');
        updateElement('totalTrades', metrics.total_trades);
        updateElement('winRate', `${metrics.win_rate.toFixed(1)}%`);
        updateElement('sharpeRatio', metrics.sharpe_ratio !== null ? metrics.sharpe_ratio.toFixed(2) : '--');
        updateElement('maxDrawdown', formatCurrency(metrics.max_drawdown), metrics.max_drawdown < 0 ? 'negative' : '');

        completeSectionSwitchLoading('performance');

        // Note: Positions table is updated by updateBotOverview() which has real-time position data

    } catch (error) {
        completeSectionSwitchLoading('performance', true);
        console.error('Error updating metrics:', error);
    }
}

/**
 * Update chart data
 * @param {number} barCount - Number of bars to display (default: activeBarRange)
 */
async function updateChartData(barCount) {
    if (!barCount) barCount = activeBarRange || 100;
    try {
        const symbol = CONFIG.symbol || 'IWM';
        const url = CONFIG.apiEndpoints.historicalBars(symbol, barCount);
        const response = await fetch(url);
        let bars = [];

        if (response.ok) {
            const json = await response.json();
            if (Array.isArray(json)) {
                bars = json;
            }
        }

        // Fallback if no bars from API
        if (!bars || bars.length === 0) {
            console.warn(`No historical bar data for ${symbol}, using currentPrice synthetic baseline`);
            const currentPrice = window.latestBotData?.currentPrice || 282.38;
            bars = generateSyntheticBars(currentPrice, barCount);
        }

        // Compute client-side SMAs as fallback for any missing values
        const closePrices = bars.map(b => Number(b.close || b.price || 0));
        const calcSma5 = calculateSMA(closePrices, 5);
        const calcSma20 = calculateSMA(closePrices, 20);
        const calcSma200 = calculateSMA(closePrices, Math.min(200, Math.max(50, Math.floor(closePrices.length * 0.8))));

        const labels = [];
        const prices = [];
        const sma5 = [];
        const sma20 = [];
        const sma200 = [];

        // Check if bars span across multiple days
        let spansMultipleDays = false;
        if (bars.length > 1) {
            const firstD = new Date(bars[0].timestamp).toDateString();
            const lastD = new Date(bars[bars.length - 1].timestamp).toDateString();
            spansMultipleDays = (firstD !== lastD);
        }

        bars.forEach((bar, idx) => {
            const d = new Date(bar.timestamp);
            let timeStr;
            if (spansMultipleDays) {
                const month = d.toLocaleDateString('en-US', { month: 'short' });
                const day = d.getDate();
                const time = d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', hour12: false });
                timeStr = `${month} ${day} ${time}`;
            } else {
                timeStr = d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', hour12: false });
            }

            labels.push(timeStr);
            const closeVal = Number(bar.close);
            prices.push(closeVal);

            // Use bot pre-calculated SMA if present and valid, otherwise client-calculated fallback
            const s5Val = (bar.sma5 !== null && bar.sma5 !== undefined) ? Number(bar.sma5) : calcSma5[idx];
            const s20Val = (bar.sma20 !== null && bar.sma20 !== undefined) ? Number(bar.sma20) : calcSma20[idx];
            const s200Val = (bar.sma200 !== null && bar.sma200 !== undefined) ? Number(bar.sma200) : calcSma200[idx];

            sma5.push(s5Val !== null && s5Val !== undefined ? Number(s5Val.toFixed(2)) : null);
            sma20.push(s20Val !== null && s20Val !== undefined ? Number(s20Val.toFixed(2)) : null);
            sma200.push(s200Val !== null && s200Val !== undefined ? Number(s200Val.toFixed(2)) : null);
        });

        // Store latest bar values for legend pill display
        const lastIdx = prices.length - 1;
        if (lastIdx >= 0) {
            latestBarValues = {
                price: prices[lastIdx],
                sma5: sma5[lastIdx],
                sma20: sma20[lastIdx],
                sma200: sma200[lastIdx],
                time: labels[lastIdx]
            };
            updateIndicatorPillValues(
                latestBarValues.price,
                latestBarValues.sma5,
                latestBarValues.sma20,
                latestBarValues.sma200,
                latestBarValues.time
            );
        }

        if (priceChart) {
            priceChart.data.labels = labels;
            priceChart.data.datasets[0].data = prices;
            priceChart.data.datasets[1].data = sma5;
            priceChart.data.datasets[2].data = sma20;
            priceChart.data.datasets[3].data = sma200;

            // Compute Y-axis bounds across all visible datasets
            let minPrice = Infinity;
            let maxPrice = -Infinity;

            [prices, sma5, sma20, sma200].forEach(dataset => {
                dataset.forEach(val => {
                    if (val !== null && val !== undefined && !isNaN(val)) {
                        minPrice = Math.min(minPrice, val);
                        maxPrice = Math.max(maxPrice, val);
                    }
                });
            });

            if (minPrice !== Infinity && maxPrice !== -Infinity) {
                const range = maxPrice - minPrice;
                const padding = Math.max(range * 0.04, 0.25);
                priceChart.options.scales.y.min = Number((minPrice - padding).toFixed(2));
                priceChart.options.scales.y.max = Number((maxPrice + padding).toFixed(2));
            }

            priceChart.update();
            console.log(`Chart updated: ${prices.length} bars, Y-range: $${minPrice.toFixed(2)}-$${maxPrice.toFixed(2)}, Latest Price: $${prices[prices.length - 1]}`);
        }

        completeSectionSwitchLoading('chart');

    } catch (error) {
        completeSectionSwitchLoading('chart', true);
        Logger.error('BotFocus', 'Failed to update chart data', error);
        console.error('Error updating chart data:', error);
    }
}

/**
 * Generate synthetic bar data for chart display when API is unavailable
 */
function generateSyntheticBars(currentPrice, count) {
    const bars = [];
    const now = new Date();
    let price = currentPrice || 282.38;

    for (let i = count - 1; i >= 0; i--) {
        const timestamp = new Date(now.getTime() - (i * 60 * 60 * 1000)); // 1-hour intervals
        const variance = (Math.random() - 0.49) * 0.8;
        price = Math.max(10, price + variance);

        bars.push({
            timestamp: timestamp.toISOString(),
            open: Number((price - 0.2).toFixed(2)),
            high: Number((price + 0.45).toFixed(2)),
            low: Number((price - 0.4).toFixed(2)),
            close: Number(price.toFixed(2)),
            volume: Math.floor(Math.random() * 500000) + 100000
        });
    }

    return bars;
}

let currentTradeHistoryFilter = 'all';
let currentTradeHistorySearch = '';

function updateTradeHistoryBadges(trades) {
    const wins = trades.filter(t => {
        const stockPnl = t.stock_pnl !== undefined ? t.stock_pnl : (t.profitLoss || 0);
        const optionPnl = t.option_pnl || 0;
        return (stockPnl + optionPnl) > 0;
    }).length;
    const losses = trades.filter(t => {
        const stockPnl = t.stock_pnl !== undefined ? t.stock_pnl : (t.profitLoss || 0);
        const optionPnl = t.option_pnl || 0;
        return (stockPnl + optionPnl) < 0;
    }).length;
    const longs = trades.filter(t => {
        const s = (t.analysis_metadata?.side || t.bucketType || '').toLowerCase();
        return s.includes('long') || s.includes('buy');
    }).length;
    const shorts = trades.filter(t => {
        const s = (t.analysis_metadata?.side || t.bucketType || '').toLowerCase();
        return s.includes('short') || s.includes('sell');
    }).length;

    const bAll = document.getElementById('th-badge-all');
    if (bAll) bAll.textContent = trades.length;
    const bWins = document.getElementById('th-badge-wins');
    if (bWins) bWins.textContent = wins;
    const bLoss = document.getElementById('th-badge-losses');
    if (bLoss) bLoss.textContent = losses;
    const bLong = document.getElementById('th-badge-longs');
    if (bLong) bLong.textContent = longs;
    const bShort = document.getElementById('th-badge-shorts');
    if (bShort) bShort.textContent = shorts;
}

function filterTradeHistoryTab(btn, filter) {
    document.querySelectorAll('#trade-history-tabs .dash-tab-btn').forEach(b => b.classList.remove('active'));
    if (btn) btn.classList.add('active');
    currentTradeHistoryFilter = filter;
    applyTradeHistoryFilters();
}
window.filterTradeHistoryTab = filterTradeHistoryTab;

function handleTradeHistorySearch(val) {
    currentTradeHistorySearch = (val || '').toLowerCase().trim();
    const clearBtn = document.getElementById('trade-history-search-clear-btn');
    if (clearBtn) clearBtn.style.display = val ? 'flex' : 'none';
    applyTradeHistoryFilters();
}
window.handleTradeHistorySearch = handleTradeHistorySearch;

function clearTradeHistorySearch() {
    const input = document.getElementById('trade-history-search');
    if (input) input.value = '';
    currentTradeHistorySearch = '';
    const clearBtn = document.getElementById('trade-history-search-clear-btn');
    if (clearBtn) clearBtn.style.display = 'none';
    applyTradeHistoryFilters();
}
window.clearTradeHistorySearch = clearTradeHistorySearch;

function applyTradeHistoryFilters() {
    const trades = window._cachedTradeHistory || [];
    let filtered = trades;

    if (currentTradeHistoryFilter === 'wins') {
        filtered = filtered.filter(t => {
            const stockPnl = t.stock_pnl !== undefined ? t.stock_pnl : (t.profitLoss || 0);
            const optionPnl = t.option_pnl || 0;
            return (stockPnl + optionPnl) > 0;
        });
    } else if (currentTradeHistoryFilter === 'losses') {
        filtered = filtered.filter(t => {
            const stockPnl = t.stock_pnl !== undefined ? t.stock_pnl : (t.profitLoss || 0);
            const optionPnl = t.option_pnl || 0;
            return (stockPnl + optionPnl) < 0;
        });
    } else if (currentTradeHistoryFilter === 'longs') {
        filtered = filtered.filter(t => {
            const s = (t.analysis_metadata?.side || t.bucketType || '').toLowerCase();
            return s.includes('long') || s.includes('buy');
        });
    } else if (currentTradeHistoryFilter === 'shorts') {
        filtered = filtered.filter(t => {
            const s = (t.analysis_metadata?.side || t.bucketType || '').toLowerCase();
            return s.includes('short') || s.includes('sell');
        });
    }

    if (currentTradeHistorySearch) {
        filtered = filtered.filter(t => {
            const seq = String(t.sequence_display || t.seqNum || t.sequence_number || '').toLowerCase();
            const reason = String(t.analysis_metadata?.exit_reason || t.reason || '').toLowerCase();
            const side = String(t.analysis_metadata?.side || t.bucketType || '').toLowerCase();
            const symbol = String(t.symbol || t.analysis_metadata?.symbol || '').toLowerCase();
            return seq.includes(currentTradeHistorySearch) || reason.includes(currentTradeHistorySearch) || side.includes(currentTradeHistorySearch) || symbol.includes(currentTradeHistorySearch);
        });
    }

    renderTradeHistoryRows(filtered);
}

function renderTradeHistoryRows(tradesToRender) {
    const tbody = document.getElementById('tradeHistoryBody');
    if (!tbody) return;

    if (tradesToRender.length === 0) {
        tbody.innerHTML = `
            <tr>
                <td colspan="15" style="text-align: center; padding: 24px; color: #a0aec0;">
                    No matching trades found
                </td>
            </tr>
        `;
        return;
    }

    tbody.innerHTML = tradesToRender.map(trade => {
        const seqNum = trade.sequence_display || trade.seqNum || trade.sequence_number || '?';
        const symbol = trade.symbol || trade.analysis_metadata?.symbol || CONFIG.symbol || 'N/A';
        const entryPrice = trade.entryPrice || 0;
        const exitPrice = trade.exitPrice || 0;
        const side = (trade.analysis_metadata?.side || trade.bucketType || 'unknown').toUpperCase();
        const quantity = trade.analysis_metadata?.quantity || trade.quantity || 0;
        const reason = formatExitReason(trade.analysis_metadata?.exit_reason || trade.reason || 'unknown');

        // Trading mode badge with status pulse
        const mode = trade.trading_mode || 'paper';
        const modeBadge = `<span class="mode-badge mode-${mode}">${mode.toUpperCase()}</span>`;

        // Extract option data (with backward compatibility)
        const stockPnl = trade.stock_pnl !== undefined ? trade.stock_pnl : trade.profitLoss;
        const optionPnl = trade.option_pnl || 0;
        const totalPnl = (trade.stock_pnl !== undefined) ? (stockPnl + optionPnl) : (trade.profitLoss || 0);
        const optionEventCount = trade.option_event_count || 0;

        // Format P&L values
        const stockPnlClass = stockPnl >= 0 ? 'positive' : 'negative';
        const stockPnlSign = stockPnl >= 0 ? '+' : '';
        const optionPnlClass = optionPnl >= 0 ? 'positive' : 'negative';
        const optionPnlSign = optionPnl >= 0 ? '+' : '';
        const totalPnlClass = totalPnl >= 0 ? 'positive' : 'negative';
        const totalPnlSign = totalPnl >= 0 ? '+' : '';

        // Effective entry order ID (some trades store it only under a
        // snake_case/metadata key, and recovered/manual/legacy legs have
        // none at all — passing 'null' made showTradeDetails alert).
        const _meta = (trade.analysis_metadata && typeof trade.analysis_metadata === 'object') ? trade.analysis_metadata : {};
        const _rawEntryOrderId = trade.entryOrderId ?? trade.entry_order_id ?? _meta.entry_order_id ?? _meta.entryOrderId ?? '';
        const entryOrderId = (_rawEntryOrderId === null || _rawEntryOrderId === 'null' || _rawEntryOrderId === 'undefined') ? '' : _rawEntryOrderId;
        const tradeIdArg = trade.trade_id || _meta.trade_id || trade.id || trade.doc_id || '';

        // Format option badge (clickable only when an entry order ID exists
        // to fetch option events by; otherwise plain text)
        const optionBadge = optionEventCount > 0
            ? (entryOrderId !== ''
                ? `<span class="option-badge" title="${optionEventCount} option events" onclick="showTradeDetails('${tradeIdArg}', '${entryOrderId}')">[${optionEventCount} 🔗]</span>`
                : `<span class="option-badge" title="${optionEventCount} option events (no entry order ID recorded)">[${optionEventCount} 🔗]</span>`)
            : '<span class="option-badge-empty">[-]</span>';

        // Format entry and exit times
        const entryTime = formatTradeTimestamp(trade.entryTime || trade.analysis_metadata?.entry_time);
        const exitTime = formatTradeTimestamp(trade.exitTime || trade.analysis_metadata?.exit_time);

        return `
            <tr>
                <td style="text-align: center; font-weight: 500;">${seqNum}</td>
                <td style="text-align: center;">${modeBadge}</td>
                <td style="font-weight: 600; color: #4299e1;">${symbol}</td>
                <td>$${entryPrice.toFixed(2)}</td>
                <td style="font-size: 0.85em; color: #a0aec0;">${entryTime}</td>
                <td>$${exitPrice.toFixed(2)}</td>
                <td style="font-size: 0.85em; color: #a0aec0;">${exitTime}</td>
                <td class="${stockPnlClass}"><strong>${stockPnlSign}$${Math.abs(stockPnl).toFixed(2)}</strong></td>
                <td class="${optionPnlClass}">${optionPnl !== 0 ? `${optionPnlSign}$${Math.abs(optionPnl).toFixed(2)}` : '-'}</td>
                <td class="${totalPnlClass}"><strong>${totalPnlSign}$${Math.abs(totalPnl).toFixed(2)}</strong></td>
                <td class="option-badge-cell">${optionBadge}</td>
                <td><span class="side-badge ${side.toLowerCase()}">${side}</span></td>
                <td>${quantity}</td>
                <td style="font-size: 0.9em;">${reason}</td>
                <td>
                    <div class="trade-actions-cell">
                        <button class="view-details-btn" onclick="showTradeDetails('${tradeIdArg}', '${entryOrderId}')" title="View trade details">View</button>
                        <button class="delete-trade-btn" onclick="confirmDeleteTradeHistoryItem('${trade.id || ''}', '${entryOrderId || ''}', '${trade.timestamp || ''}', '${trade.trade_id || (trade.analysis_metadata?.trade_id || '')}', '${seqNum}')" title="Delete trade ${seqNum}">Delete</button>
                    </div>
                </td>
            </tr>
        `;
    }).join('');
}

/**
 * Update trade history table (v5.0.0 - Added trading mode filtering)
 *
 * Fetches all trades and filters by current profile mode (paper/live).
 * This ensures users only see trades matching their current trading mode,
 * preventing confusion between simulated and real money trades.
 *
 * Flow:
 * 1. Get current profile (paper or live) from cache or backend
 * 2. Fetch all trades from Firestore
 * 3. Filter trades where trading_mode matches current profile
 * 4. Display last 25 filtered trades with MODE badge
 * 5. Update trade count to show which mode is displayed
 */
async function updateTradeHistory() {
    try {
        // v5.0.0: Get current profile with caching (reduces API calls)
        const currentProfile = await getCurrentProfile();

        // Fetch all trades (no limit) then filter for current profile
        console.log('[TRADE HISTORY] Fetching all trades...');
        const response = await fetch('/api/trade-history/all', {
            credentials: 'include'
        });

        if (response.status === 401) {
            handleSessionExpired();
            return;
        }

        if (!response.ok) {
            throw new Error(`HTTP ${response.status}: ${response.statusText}`);
        }

        const data = await response.json();

        const tbody = document.getElementById('tradeHistoryBody');
        if (!tbody) {
            console.error('Trade history table body not found');
            return;
        }

        // Extract trades array
        const trades = Array.isArray(data) ? data : (data.trades || []);
        console.log(`[TRADE HISTORY] Total trades fetched: ${trades.length}`);

        // Filter by mode (live vs paper vs all) AND current bot's symbol
        const portfolioFilter = localStorage.getItem('portfolioFilter') || 'all';
        ['live', 'paper', 'all'].forEach(m => {
            const btn = document.getElementById(`filterBtn${m.charAt(0).toUpperCase() + m.slice(1)}`);
            if (btn) {
                if (m === portfolioFilter) btn.classList.add('active');
                else btn.classList.remove('active');
            }
        });
        const filteredTrades = trades.filter(trade => {
            const tradeMode = trade.trading_mode || 'paper';
            const tradeSymbol = (trade.symbol || trade.analysis_metadata?.symbol || '').toUpperCase();
            if (CONFIG && CONFIG.symbol && tradeSymbol !== CONFIG.symbol) return false;
            if (portfolioFilter === 'live') return tradeMode === 'live';
            if (portfolioFilter === 'paper') return tradeMode === 'paper';
            return true;
        });
        console.log(`[TRADE HISTORY] Filtered to ${filteredTrades.length} trades (${portfolioFilter.toUpperCase()} scope) for ${CONFIG.symbol}`);

        // Display filtered trades (last 25)
        const allTrades = filteredTrades.slice(0, 25);

        console.log(`[TRADE HISTORY] Loaded ${allTrades.length} ${currentProfile.toUpperCase()} trades (${trades.length} total)`);

        // Cache trades for modal performance optimization & interactive filtering
        window._cachedTradeHistory = allTrades;

        // Update count display with filter info
        const countEl = document.getElementById('tradeCount');
        if (countEl) {
            const scopeLabel = portfolioFilter === 'all' ? 'All' : (portfolioFilter.charAt(0).toUpperCase() + portfolioFilter.slice(1));
            countEl.textContent = `Last ${allTrades.length} trades (${scopeLabel})`;
        }

        updateTradeHistoryBadges(allTrades);
        applyTradeHistoryFilters();
        completeSectionSwitchLoading('tradeHistory');
    } catch (error) {
        completeSectionSwitchLoading('tradeHistory', true);
        console.error('Error updating trade history:', error);
        const tbody = document.getElementById('tradeHistoryBody');
        if (tbody) {
            tbody.innerHTML = `
                <tr>
                    <td colspan="15" style="text-align: center; padding: 20px; color: #f56565;">
                        ⚠️ Error loading trades: ${error.message}
                    </td>
                </tr>
            `;
        }
    }
}

/**
 * Format exit reason for display
 */
function formatExitReason(reason) {
    const reasonMap = {
        'profit_target': 'Profit Target',
        'stop_loss': 'Stop Loss',
        'trailing_stop': 'Trailing Stop',
        'break_even_lock': '🔒 Break-Even Lock',
        'break_even_lock_exit': '🔒 Break-Even Lock Exit',
        'time_decay_stagnation': '⌛ Time Decay Stagnation',
        'scale_out_target': '💰 Tier 1 Scale-Out',
        'scale_out': '💰 Tier 1 Scale-Out',
        'pyramid_add': '📈 Pyramid Scale-In Add',
        'regime_flip_to_bear_loss_cut': '🐻 Regime Flip Loss Cut',
        'regime_flip': '🔄 Regime Flip Exit',
        'sma_reversal': 'SMA Reversal',
        'sma_slope_reversal': '📉 SMA Slope Reversal',
        'intraday_peak_giveback_shield': '🛡️ Peak Giveback Shield',
        'orb_breakdown_shield': '🛡️ ORB Breakdown Shield',
        'gap_up_fade_shield': '🛡️ Gap Fade Shield',
        'premarket_trap_shield': '🛡️ Premarket Trap Shield',
        'morning_distribution_shield': '🛡️ Morning Distribution Shield',
        'market_close': 'Market Close',
        'manual': 'Manual Exit',
        'unknown': 'Unknown'
    };
    return reasonMap[reason] || reason.replace(/_/g, ' ').replace(/\b\w/g, l => l.toUpperCase());
}


/**
 * Format trade timestamp for display
 */
function formatTradeTimestamp(timestamp) {
    if (!timestamp) return '--';

    try {
        const date = new Date(timestamp);

        // Always show date and time for all trades (not just older ones)
        // This ensures clarity even when viewing positions closed earlier today
        return date.toLocaleString('en-US', {
            month: 'short',
            day: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
            timeZone: 'America/New_York'  // Force Eastern Time to match trading hours
        });
    } catch (e) {
        return timestamp.substring(0, 16).replace('T', ' ');
    }
}

/**
 * Prompt confirmation and delete a trade from history and database.
 * Reconciles trade history, bot metrics, badge counts, and table rows to eliminate discrepancies.
 */
async function confirmDeleteTradeHistoryItem(docId, entryOrderId, timestamp, tradeId, seqNum) {
    const trade = (window._cachedTradeHistory || []).find(t =>
        (docId && t.id === docId) ||
        (entryOrderId && String(t.entryOrderId) === String(entryOrderId)) ||
        (timestamp && t.timestamp === timestamp) ||
        (tradeId && (t.trade_id === tradeId || t.analysis_metadata?.trade_id === tradeId))
    ) || {};

    const seqDisplay = seqNum || trade.sequence_display || trade.seqNum || '?';
    const symbol = trade.symbol || trade.analysis_metadata?.symbol || CONFIG.symbol || '';
    const stockPnl = trade.stock_pnl !== undefined ? trade.stock_pnl : (trade.profitLoss || 0);
    const optionPnl = trade.option_pnl || 0;
    const totalPnl = (stockPnl + optionPnl);
    const pnlFormatted = (totalPnl >= 0 ? '+' : '') + '$' + Math.abs(totalPnl).toFixed(2);
    const entryPrice = trade.entryPrice ? `$${trade.entryPrice.toFixed(2)}` : '--';
    const exitPrice = trade.exitPrice ? `$${trade.exitPrice.toFixed(2)}` : '--';

    const confirmMsg = `Are you sure you want to delete trade #${seqDisplay} (${symbol})?\n\n` +
        `• Total P&L: ${pnlFormatted}\n` +
        `• Entry Price: ${entryPrice}\n` +
        `• Exit Price: ${exitPrice}\n\n` +
        `This will permanently remove the trade record and automatically update all metrics, P&L calculations, and badge counts.\n\n` +
        `This action cannot be undone.`;

    if (!confirm(confirmMsg)) {
        return;
    }

    try {
        // Show busy indicator
        document.body.style.cursor = 'wait';

        const params = new URLSearchParams();
        if (docId) params.append('doc_id', docId);
        if (timestamp) params.append('timestamp', timestamp);
        if (entryOrderId) params.append('entry_order_id', entryOrderId);
        if (tradeId) params.append('trade_id', tradeId);

        const response = await fetch(`/api/trade-history/delete?${params.toString()}`, {
            method: 'DELETE',
            credentials: 'include',
            headers: {
                'Content-Type': 'application/json'
            }
        });

        if (!response.ok) {
            let errorDetail = `Status ${response.status}`;
            try {
                const errData = await response.json();
                errorDetail = errData.detail || errData.message || errorDetail;
            } catch (_) {}
            throw new Error(errorDetail);
        }

        const result = await response.json();
        console.log(`[TRADE HISTORY] Successfully deleted trade #${seqDisplay}:`, result);

        // Optimistically remove from window._cachedTradeHistory immediately to avoid delay
        if (window._cachedTradeHistory) {
            window._cachedTradeHistory = window._cachedTradeHistory.filter(t =>
                !(docId && t.id === docId) &&
                !(entryOrderId && String(t.entryOrderId) === String(entryOrderId)) &&
                !(timestamp && t.timestamp === timestamp) &&
                !(tradeId && (t.trade_id === tradeId || t.analysis_metadata?.trade_id === tradeId))
            );
            updateTradeHistoryBadges(window._cachedTradeHistory);
            applyTradeHistoryFilters();
            const countEl = document.getElementById('tradeCount');
            if (countEl) {
                const currentProfile = (await getCurrentProfile().catch(() => 'paper')) || 'paper';
                countEl.textContent = `Last ${window._cachedTradeHistory.length} ${currentProfile.toUpperCase()} trades`;
            }
        }

        // Close trade modal if currently viewing this trade
        if (typeof closeTradeModal === 'function') {
            closeTradeModal();
        }

        // Parallel refresh across all affected endpoints to ensure NO discrepancies:
        // 1. updateTradeHistory() - fresh pull from /api/trade-history/all
        // 2. updateTradesData() - fresh bot metrics (todayPnl, netPnl, totalTrades, winRate, sharpe, drawdown)
        // 3. updateBotOverview() - bot status overview
        await Promise.all([
            updateTradeHistory(),
            typeof updateTradesData === 'function' ? updateTradesData() : Promise.resolve(),
            typeof updateBotOverview === 'function' ? updateBotOverview() : Promise.resolve()
        ]);

    } catch (err) {
        console.error('Error deleting trade:', err);
        alert(`❌ Error deleting trade: ${err.message}`);
    } finally {
        document.body.style.cursor = 'default';
    }
}
window.confirmDeleteTradeHistoryItem = confirmDeleteTradeHistoryItem;
window.deleteTrade = confirmDeleteTradeHistoryItem;

/**
 * Update logs data
 */
async function updateLogsData() {
    try {
        const response = await fetch(CONFIG.apiEndpoints.logs(CONFIG.botId), {
            credentials: 'include'
        });

        if (response.status === 401) {
            handleSessionExpired();
            return;
        }

        if (!response.ok) {
            throw new Error(`HTTP ${response.status}: ${response.statusText}`);
        }

        const data = await response.json();

        const logsContainer = document.getElementById('logsContainer');
        if (!logsContainer) return;

        // Ensure logs is an array
        const logs = Array.isArray(data) ? data : (data.logs && Array.isArray(data.logs) ? data.logs : []);

        // Check if data has changed to avoid flickering
        const newContent = JSON.stringify(logs.slice(-20));
        if (logsContainer.dataset.lastContent === newContent) {
            completeSectionSwitchLoading('logs');
            return; // No changes, don't update
        }
        logsContainer.dataset.lastContent = newContent;

        // Get current active filter before updating
        const activeFilterBtn = document.querySelector('.filter-btn.active');
        const activeFilter = activeFilterBtn ? activeFilterBtn.textContent.trim().toLowerCase() : 'all';

        // Clear and repopulate
        logsContainer.innerHTML = '';

        if (logs.length === 0) {
            logsContainer.innerHTML = '<div class="log-entry" style="text-align: center; color: #a0aec0;">No logs available</div>';
            completeSectionSwitchLoading('logs');
            return;
        }

        logs.slice(-20).reverse().forEach(log => {
            const logEntry = document.createElement('div');
            logEntry.className = 'log-entry';

            // Strategy-based filtering: hide logs with incompatible strategy tags
            const logMessage = log.message || '';
            const activeStrategy = window.activeStrategy || 'momentum'; // default to momentum

            // Check if log has a strategy tag
            const hasSMATag = logMessage.includes('[SMA]');
            const hasMomentumTag = logMessage.includes('[MOMENTUM]');

            // Hide SMA logs when using momentum strategy, and vice versa
            let shouldHideByStrategy = false;
            if (activeStrategy === 'momentum' && hasSMATag) {
                shouldHideByStrategy = true;
            } else if (activeStrategy === 'sma_crossover' && hasMomentumTag) {
                shouldHideByStrategy = true;
            }

            // Apply severity filter immediately when creating the entry
            const severity = (log.severity || 'Info').toLowerCase();
            const shouldShow = activeFilter === 'all' ||
                              (activeFilter === 'warn' && severity === 'warning') ||
                              (activeFilter === severity);

            if (!shouldShow || shouldHideByStrategy) {
                logEntry.style.display = 'none';
            }

            // Log text is operator/bot supplied: insert it as text, never as
            // markup. A payload in `log.message` used to execute via innerHTML.
            logEntry.innerHTML = `
                <span class="log-time"></span>
                <span class="log-severity"></span>
                <span class="log-component"></span>
                <span class="log-event"></span>
                <span class="log-message"></span>
            `;
            const severityEl = logEntry.querySelector('.log-severity');
            const severityClass = (log.severity || 'info').toLowerCase().replace(/[^a-z0-9_-]/g, '');
            if (severityClass) {
                severityEl.classList.add(severityClass);
            }
            logEntry.querySelector('.log-time').textContent = log.timestamp || '--:--:--';
            severityEl.textContent = log.severity || 'Info';
            logEntry.querySelector('.log-component').textContent = log.component || 'System';
            logEntry.querySelector('.log-event').textContent = log.event || 'Event';
            logEntry.querySelector('.log-message').textContent = log.message || '';
            logsContainer.appendChild(logEntry);
        });

        completeSectionSwitchLoading('logs');

    } catch (error) {
        completeSectionSwitchLoading('logs', true);
        console.error('Error updating logs:', error);
    }
}

// Downward (SHORT) buckets are stored with this key offset so they can never
// collide with upward (LONG) bucket keys at any scale (see config.py in the engine).
const DOWNWARD_BUCKET_DISPLAY_OFFSET = 1000;

/**
 * Discover every bucket<N> payload on a bot document and normalize the display
 * attributes. Returns shallow copies so the Firestore-backed payloads are not
 * mutated. `group` / `bucket_id` written by the engine are authoritative; the
 * numeric key suffix is only a fallback for older/partial records.
 */
function getAllBuckets(botData) {
    if (!botData) return [];

    return Object.keys(botData)
        .filter(key => /^bucket\d+$/.test(key))
        .map(key => {
            const bucket = botData[key];
            if (!bucket) return null;

            const keyNumber = parseInt(key.slice('bucket'.length), 10);
            const rawId = bucket.bucket_id;
            const bucketId = (rawId !== undefined && rawId !== null &&
                              Number.isFinite(Number(rawId)) && Number(rawId) > 0)
                ? Number(rawId)
                : (keyNumber > DOWNWARD_BUCKET_DISPLAY_OFFSET
                    ? keyNumber - DOWNWARD_BUCKET_DISPLAY_OFFSET
                    : keyNumber);
            const group = (bucket.group === 'upward' || bucket.group === 'downward')
                ? bucket.group
                : (keyNumber > DOWNWARD_BUCKET_DISPLAY_OFFSET ? 'downward' : 'upward');

            return {
                ...bucket,
                // Display badge uses the raw id (1..N per direction); the
                // numeric Firestore key is only a collision-free storage key.
                bucketNumber: bucketId,
                bucketKeyNumber: keyNumber,
                bucket_id: bucketId,
                group
            };
        })
        .filter(Boolean);
}

/**
 * Helper function to get all active buckets from bot data
 */
function getActiveBuckets(botData) {
    return getAllBuckets(botData)
        .filter(bucket => bucket.entryPrice && bucket.quantity)
        .sort((a, b) => {
            if (a.group !== b.group) return a.group < b.group ? -1 : 1;
            return a.bucket_id - b.bucket_id;
        });
}

/**
 * Helper function to get the first active bucket from bot data
 */
function getActiveBucket(botData) {
    const buckets = getActiveBuckets(botData);
    return buckets.length > 0 ? buckets[0] : null;
}

/**
 * Update merged position and orders table
 * Combines position info with associated orders (stop loss, profit target, covered call)
 */
function updatePositionOrdersTable(botData) {
    const tbody = document.getElementById('positionOrdersTableBody');
    const statusEl = document.getElementById('positionOrdersStatus');

    if (!tbody) {
        console.error('Position/Orders table body not found');
        return;
    }

    // Get active buckets from bot data
    const activeBuckets = getActiveBuckets(botData);

    // FORCE UPDATE: Clear cache to fix stuck state when empty
    if (activeBuckets.length === 0) {
        tbody.dataset.lastContent = ''; // Clear cache for empty state
    }

    // Round values to avoid floating point precision issues in hash
    const roundPrice = (val) => val ? Math.round(val * 100) / 100 : null;
    const roundPnL = (val) => val ? Math.round(val * 100) / 100 : null;

    const createBtn = document.getElementById('createPositionBtn');

    if (activeBuckets.length === 0) {
        // If position creation is in-flight for this bot, keep the loading row intact
        if (isCreatingPosition && creatingBotId === CONFIG.botId) {
            return;
        }

        // Keep the button available; only an in-flight creation for THIS bot holds it.
        if (createBtn && !(isCreatingPosition && creatingBotId === CONFIG.botId)) {
            createBtn.disabled = false;
            createBtn.classList.remove('loading');
            createBtn.innerHTML = '<span>+</span> Create Position';
            createBtn.title = 'Create a new position for this bot';
        }

        // No active position - check if already showing empty state
        const emptyStateHash = JSON.stringify({ hasPosition: false });
        if (tbody.dataset.lastContent === emptyStateHash) {
            return; // Already showing empty state
        }

        tbody.dataset.lastContent = emptyStateHash;
        tbody.innerHTML = `
            <tr>
                <td colspan="8" style="text-align: center; padding: 20px; color: #a0aec0;">
                    No active position
                </td>
            </tr>
        `;
        if (statusEl) statusEl.textContent = 'No active position';
        return;
    }

    // Active position exists: if we were creating a position for this bot, finalize creating state
    if (isCreatingPosition && creatingBotId === CONFIG.botId) {
        isCreatingPosition = false;
        creatingBotId = null;
        if (positionCommandPollTimer) {
            clearInterval(positionCommandPollTimer);
            positionCommandPollTimer = null;
        }
    }

    // Multiple concurrent positions are allowed; capital is gated by the engine.
    // Only an in-flight creation for THIS bot keeps the button disabled.
    if (createBtn && !(isCreatingPosition && creatingBotId === CONFIG.botId)) {
        createBtn.disabled = false;
        createBtn.classList.remove('loading');
        createBtn.innerHTML = '<span>+</span> Create Position';
        createBtn.title = 'Create another position for this bot (subject to available capital)';
    }

    // Check for unrecoverable/reconcile-failed buckets across all bot buckets (#199)
    let unrecoverableWarning = '';
    for (const b of getAllBuckets(botData)) {
        if (b.optionState === 'UNRECOVERABLE') {
            unrecoverableWarning = `⚠️ Bucket #${b.bucketNumber} option UNRECOVERABLE — entry blocked!`;
            break;
        } else if (b.optionState === 'RECONCILE_FAILED') {
            unrecoverableWarning = `⚠️ Bucket #${b.bucketNumber} option RECONCILE_FAILED — broker audit pending.`;
            break;
        }
    }

    const symbol = CONFIG?.symbol || botData?.symbol || 'N/A';

    // Hash the display values for change detection across all active buckets
    const newContent = JSON.stringify({
        hasPosition: true,
        count: activeBuckets.length,
        buckets: activeBuckets.map(b => ({
            bucketNum: b.bucketNumber,
            quantity: b.quantity,
            entryPrice: roundPrice(b.entryPrice),
            markPrice: roundPrice(b.currentPrice || botData.currentPrice || b.entryPrice),
            unrealizedPnL: roundPnL(b.unrealizedPnL),
            stopLoss: roundPrice(b.stopLossPrice),
            target: roundPrice(b.profitTargetPrice),
            breakEvenStage: b.break_even_stage || b.breakEvenStage,
            tieredProfitLocked: b.tiered_profit_locked || b.tieredProfitLocked,
            breakEvenLocked: b.break_even_locked || b.breakEvenLocked,
            pyramidExecuted: b.pyramid_executed || b.pyramidExecuted,
            pyramidAddQuantity: b.pyramid_add_quantity || b.pyramidAddQuantity,
            residenceActive: b.residence_active || b.residenceActive,
            optionSold: b.optionSold,
            optionStrike: roundPrice(b.optionStrike),
            optionPremium: roundPrice(b.optionPremium),
            optionCurrentValue: roundPrice(b.optionCurrentValue),
            optionState: b.optionState,
            optionMtmBasis: b.optionMtmBasis,
            optionMtmStale: b.optionMtmStale === true,
            optionPnlConfidence: b.optionPnlConfidence
        })),
        warning: unrecoverableWarning
    });

    if (tbody.dataset.lastContent === newContent) {
        return; // No changes, don't update
    }

    const previouslySelectedId = document.querySelector('input[name="selectedPosition"]:checked')?.value;
    const strategyTag = 'SMA Crossover';
    let rowsHtml = '';

    activeBuckets.forEach(activeBucket => {
        const bucketNum = activeBucket.bucketNumber || 1;
        const quantity = activeBucket.quantity || 100;
        const avgPrice = activeBucket.entryPrice || 0;
        const markPrice = activeBucket.currentPrice || botData.currentPrice || avgPrice;

        // Bot unrealizedPnL is already combined stock+option (exclusive
        // formula) — do NOT add a JS option gain on top (double-count;
        // MTM==0 sentinel credited the full premium). See tile fix.
        const stockUnrealizedPnL = activeBucket.unrealizedPnL != null
            ? activeBucket.unrealizedPnL
            : ((markPrice - avgPrice) * quantity);
        const unrealizedPnL = stockUnrealizedPnL;
        const pnlPercent = (avgPrice * quantity) > 0 ? (unrealizedPnL / (avgPrice * quantity)) * 100 : 0;

        // Orders info
        const stopLoss = activeBucket.stopLossPrice || null;
        const target = activeBucket.profitTargetPrice || null;

        // Stepped stop loss badge
        const breakEvenStage = activeBucket.break_even_stage || activeBucket.breakEvenStage;
        const tieredProfitLocked = activeBucket.tiered_profit_locked || activeBucket.tieredProfitLocked;
        const isShort = (activeBucket.side || 'long').toLowerCase() === 'short';
        const isBreakEvenLocked = activeBucket.break_even_locked || activeBucket.breakEvenLocked || (isShort ? (stopLoss !== null && stopLoss <= avgPrice) : (stopLoss !== null && stopLoss >= avgPrice));

        let stopLossBadge = '<span style="color: #718096;">--</span>';
        if (stopLoss !== null && stopLoss !== undefined) {
            if (tieredProfitLocked || breakEvenStage === 'profit_floor') {
                stopLossBadge = `<span class="order-badge stop" style="background:#22543d; border-color:#38a169; color:#9ae6b4;">$${stopLoss.toFixed(2)} <small style="display:block; font-size:0.75em;">💰 +1.0R Floor</small></span>`;
            } else if (breakEvenStage === 'cost_basis') {
                stopLossBadge = `<span class="order-badge stop" style="background:#2c5282; border-color:#4299e1; color:#bee3f8;">$${stopLoss.toFixed(2)} <small style="display:block; font-size:0.75em;">🔒 Scratch Lock</small></span>`;
            } else if (breakEvenStage === 'buffer') {
                stopLossBadge = `<span class="order-badge stop" style="background:#2a4365; border-color:#63b3ed; color:#ebf8ff;">$${stopLoss.toFixed(2)} <small style="display:block; font-size:0.75em;">🛡️ Buffer Lock</small></span>`;
            } else if (isBreakEvenLocked) {
                stopLossBadge = `<span class="order-badge stop">$${stopLoss.toFixed(2)} <small style="display:block; font-size:0.75em;">🔒 Break-Even</small></span>`;
            } else {
                stopLossBadge = `<span class="order-badge stop">$${stopLoss.toFixed(2)}</span>`;
            }
        }

        // Covered call info (#194, #195, #199)
        let coveredCallDisplay = '--';
        if (activeBucket.optionSold) {
            let parts = [];
            if (activeBucket.optionStrike && activeBucket.optionExpiration) {
                const expiration = new Date(activeBucket.optionExpiration).toLocaleDateString('en-US', {
                    month: 'short',
                    day: 'numeric'
                });
                const premium = activeBucket.optionPremium || 0;
                parts.push(`${expiration} $${activeBucket.optionStrike}C`);
                parts.push(`<small style="color: #48bb78;">+$${premium.toFixed(2)}</small>`);
            }

            // MTM valuation and basis (#194/#195). The published confidence
            // label wins; STALE_BROKER_MID and BLACK_SCHOLES are deliberately
            // louder than a fresh broker quote so an estimate is not mistaken
            // for a realisable mark.
            if (activeBucket.optionCurrentValue != null && activeBucket.optionCurrentValue > 0) {
                const confidence = getOptionMarkConfidence(activeBucket);
                const basisTag = optionConfidenceTag(confidence);
                parts.push(`<small style="color: #a0aec0;">MTM: $${activeBucket.optionCurrentValue.toFixed(2)} ${basisTag}</small>`);
            }

            // Option lifecycle state badge (#199)
            const optState = activeBucket.optionState;
            if (optState === 'UNRECOVERABLE') {
                parts.push('<div style="margin-top:3px;"><span class="badge badge-danger" style="background:#e53e3e; color:#fff; padding:2px 6px; border-radius:4px; font-size:0.75em; font-weight:bold; letter-spacing:0.5px;">⚠️ UNRECOVERABLE</span></div>');
            } else if (optState === 'RECONCILE_FAILED') {
                parts.push('<div style="margin-top:3px;"><span class="badge badge-warning" style="background:#dd6b20; color:#fff; padding:2px 6px; border-radius:4px; font-size:0.75em; font-weight:bold; letter-spacing:0.5px;">⚠️ RECONCILE_FAILED</span></div>');
            } else if (optState === 'CLOSING') {
                parts.push('<div style="margin-top:3px;"><span class="badge badge-info" style="background:#3182ce; color:#fff; padding:2px 6px; border-radius:4px; font-size:0.75em;">CLOSING</span></div>');
            }

            if (parts.length > 0) {
                coveredCallDisplay = parts.join('<br>');
            }
        }

        const pnlClass = unrealizedPnL >= 0 ? 'positive' : 'negative';
        const pnlSign = unrealizedPnL >= 0 ? '+' : '';
        const pnlIndicator = unrealizedPnL >= 0 ? '↑' : '↓';
        // #194/#195: a stale/model option mark is not a market quote. Surface
        // that on the P&L cell too, not only in the covered-call column.
        const tableOptionConfidence = getOptionMarkConfidence(activeBucket);
        const pnlConfidenceTag = (activeBucket.optionSold && activeBucket.optionCurrentValue > 0 &&
                (tableOptionConfidence === 'STALE' || tableOptionConfidence === 'MODEL'))
            ? `<div style="font-size:0.75em;">${optionConfidenceTag(tableOptionConfidence)} <span style="color:#a0aec0;">option mark</span></div>`
            : '';

        // Generate unique position ID
        const currentBotId = CONFIG?.botId || botData?.botId || 1;
        const positionId = `${currentBotId}-${symbol}-${activeBucket.group || 'unknown'}-${activeBucket.bucket_id || bucketNum}`;
        const isChecked = previouslySelectedId === positionId ? 'checked' : '';

        const residenceActive = activeBucket.residence_active || activeBucket.residenceActive;
        const pyramidExecuted = activeBucket.pyramid_executed || activeBucket.pyramidExecuted;
        const pyramidAddQuantity = activeBucket.pyramid_add_quantity || activeBucket.pyramidAddQuantity || 50;

        let qtyHtml = `<div style="font-weight: 600;">${quantity} shares`;
        if (pyramidExecuted) {
            qtyHtml += ` <span class="badge" style="background: #276749; color: #fff; padding: 1px 5px; border-radius: 3px; font-size: 0.75em; margin-left: 4px;" title="Pyramided scale-in executed">📈 Pyramided (+${pyramidAddQuantity})</span>`;
        }
        qtyHtml += `</div>`;
        qtyHtml += `
            <div style="font-size: 0.85em; color: #a0aec0;">
                Entry: $${avgPrice.toFixed(2)} | Mark: $${markPrice.toFixed(2)}
            </div>
        `;
        if (residenceActive) {
            qtyHtml += `
                <div style="margin-top: 3px;">
                    <span class="badge" style="background: #2b6cb0; color: #fff; padding: 2px 6px; border-radius: 4px; font-size: 0.75em; font-weight: 600;" title="Trend-capture residence active — scalp churn shields deferred to ATR trailing stop">🏡 Trend Residence</span>
                </div>
            `;
        }

        let symbolHtml = `<strong>${symbol}</strong>`;
        if (activeBuckets.length > 1 || bucketNum > 1) {
            symbolHtml += ` <span class="badge" style="background: #4a5568; color: #fff; padding: 1px 5px; border-radius: 3px; font-size: 0.75em; margin-left: 4px;">B#${bucketNum}</span>`;
        }

        rowsHtml += `
            <tr class="position-row" data-position-id="${positionId}">
                <td style="text-align: center;">
                    <input type="radio" name="selectedPosition" value="${positionId}" class="position-selector" ${isChecked}>
                </td>
                <td>${symbolHtml}</td>
                <td>${qtyHtml}</td>
                <td>
                    <div class="${pnlClass}" style="font-weight: 700; font-size: 1.05em;">
                        ${pnlIndicator} ${pnlSign}$${Math.abs(unrealizedPnL).toFixed(2)}
                    </div>
                    <div class="${pnlClass}" style="font-size: 0.85em;">
                        ${pnlSign}${pnlPercent.toFixed(2)}%
                    </div>
                    ${pnlConfidenceTag}
                </td>
                <td>${stopLossBadge}</td>
                <td>
                    ${target ? `<span class="order-badge target">$${target.toFixed(2)}</span>` : '<span style="color: #718096;">--</span>'}
                </td>
                <td style="font-size: 0.9em;">
                    ${coveredCallDisplay}
                </td>
                <td><span class="strategy-tag">${strategyTag}</span></td>
            </tr>
        `;
    });

    tbody.innerHTML = rowsHtml;
    // Record the content hash only AFTER a successful render: setting it
    // before row-building poisoned the cache when a row-build throw
    // (e.g. null optionCurrentValue .toFixed) left the table permanently
    // stuck on its previous ("No active position") content.
    tbody.dataset.lastContent = newContent;

    // Update status
    if (statusEl) {
        if (unrecoverableWarning) {
            statusEl.textContent = unrecoverableWarning;
            statusEl.style.color = '#e53e3e';
            statusEl.style.fontWeight = 'bold';
        } else {
            const side = (activeBuckets[0].side || 'long').toUpperCase();
            if (activeBuckets.length === 1) {
                const residenceTag = (activeBuckets[0].residence_active || activeBuckets[0].residenceActive) ? ' (🏡 Residence Active)' : '';
                statusEl.textContent = `${side} - 1 position active (Bucket #${activeBuckets[0].bucketNumber})${residenceTag}`;
            } else {
                const bNums = activeBuckets.map(b => `#${b.bucketNumber}`).join(', ');
                statusEl.textContent = `${side} - ${activeBuckets.length} positions active (Buckets: ${bNums})`;
            }
            statusEl.style.color = '';
            statusEl.style.fontWeight = '';
        }
    }

    // Add event listener for position selection
    const radioButtons = tbody.querySelectorAll('.position-selector');
    radioButtons.forEach(radio => {
        radio.addEventListener('change', (e) => {
            const positionId = e.target.value;
            console.log('Position selected:', positionId);
            // Enable/disable close position button based on selection
            const closeBtn = document.getElementById('closePositionBtn');
            if (closeBtn) {
                closeBtn.disabled = !e.target.checked;
            }
        });
    });

    // Update close position button state based on current selection
    const closeBtn = document.getElementById('closePositionBtn');
    if (closeBtn) {
        closeBtn.disabled = !tbody.querySelector('.position-selector:checked');
    }
}

/**
 * Update positions table (DEPRECATED - replaced by updatePositionOrdersTable)
 */
function updatePositionsTable(botData) {
    // Redirect to merged table
    updatePositionOrdersTable(botData);
}

/**
 * Update orders table (DEPRECATED - replaced by updatePositionOrdersTable)
 */
function updateOrdersTable() {
    // Orders are now shown in the merged position/orders table
    // This function is kept for compatibility but does nothing
    console.log('[DEPRECATED] updateOrdersTable called - now handled by updatePositionOrdersTable');
}

/**
 * Helper function to format time since (seconds ago)
 */
function formatTimeSince(seconds) {
    if (seconds < 60) {
        return `${Math.floor(seconds)}s ago`;
    } else if (seconds < 3600) {
        return `${Math.floor(seconds / 60)}m ago`;
    } else if (seconds < 86400) {
        return `${Math.floor(seconds / 3600)}h ago`;
    } else {
        return `${Math.floor(seconds / 86400)}d ago`;
    }
}

// ============================================================================
// TRADE DETAILS MODAL (Phase 4 - Unified Dashboard Update)
// ============================================================================

/**
 * Show trade details modal with option events timeline
 */
async function showTradeDetails(tradeId, entryOrderId) {
    // Recovered/manual/legacy trades legitimately have no entry order ID
    // (null in Firestore). They must still open: look the trade up by
    // trade_id/doc id and skip the option-events fetch, instead of alerting.
    const _clean = (v) => (v === null || v === undefined || v === 'null' || v === 'undefined' || v === '') ? '' : String(v);
    const _tradeEntryOrderId = (t) => _clean(
        t.entryOrderId ?? t.entry_order_id ?? t.analysis_metadata?.entry_order_id ?? t.analysis_metadata?.entryOrderId
    );
    const _findTrade = (trades) => {
        const wantedTradeId = _clean(tradeId);
        const wantedOrderId = _clean(entryOrderId);
        const list = trades || [];
        // Trade/doc ID first: IBKR order IDs recycle across sessions and
        // symbols, so an order-ID-only match later in an all-symbols
        // fallback list must not shadow the exact trade_id match.
        if (wantedTradeId !== '') {
            const byTradeId = list.find(t =>
                _clean(t.trade_id) === wantedTradeId ||
                _clean(t.analysis_metadata?.trade_id) === wantedTradeId ||
                _clean(t.id) === wantedTradeId || _clean(t.doc_id) === wantedTradeId);
            if (byTradeId) return byTradeId;
        }
        if (wantedOrderId !== '') {
            return list.find(t => _tradeEntryOrderId(t) === wantedOrderId) || null;
        }
        return null;
    };

    try {
        // Show loading indicator
        document.body.style.cursor = 'wait';

        // Optimization: Get trade from cache (already loaded in trade history table)
        // This avoids re-fetching all 25 trades just to find one
        let trade = _findTrade(window._cachedTradeHistory || []);

        // If trade not in cache, fall back to API (shouldn't happen)
        if (!trade) {
            console.warn('Trade not in cache, fetching from API...');
            const tradesResponse = await fetch('/api/trade-history/all');
            const tradesData = await tradesResponse.json();
            const trades = tradesData.trades || [];
            trade = _findTrade(trades);
        }

        if (!trade) {
            console.error('Trade not found for trade/order ID:', tradeId, entryOrderId);
            alert(`⚠️ Trade Not Found\n\nTrade ID: ${_clean(tradeId) || 'N/A'}\nEntry Order ID: ${_clean(entryOrderId) || 'none recorded'}\n\nThis trade may have been deleted or the data is not yet synchronized.`);
            document.body.style.cursor = 'default';
            return;
        }

        // Fetch option events only when an entry order ID exists to key on;
        // a fetch failure must not block the stock-position details, but
        // must be visible: totals below would otherwise silently read as
        // stock-only P&L.
        let optionEvents = [];
        let optionEventsUnavailable = false;
        const effectiveEntryOrderId = _tradeEntryOrderId(trade);
        if (effectiveEntryOrderId !== '') {
            try {
                const optionEventsResponse = await fetch(`/api/option-events/${effectiveEntryOrderId}`);
                if (optionEventsResponse.ok) {
                    const optionEventsData = await optionEventsResponse.json();
                    optionEvents = optionEventsData.events || [];
                } else {
                    optionEventsUnavailable = true;
                    console.warn(`Option events fetch failed: ${optionEventsResponse.status}`);
                }
            } catch (e) {
                optionEventsUnavailable = true;
                console.warn('Option events fetch failed, showing trade without them:', e);
            }
        }

        // Compute option P&L from live events (more reliable than trade.option_pnl which may be stale/missing)
        const optionPnlFromEvents = optionEvents.reduce((sum, e) => sum + (e.premium || 0), 0);

        // v5.0.0: Get trading mode for badge display
        const tradingMode = trade.trading_mode || 'paper';
        const modeBadge = `<span class="mode-badge mode-${tradingMode}" style="margin-left: 10px; padding: 4px 10px; border-radius: 4px; font-size: 0.8em;">${tradingMode.toUpperCase()}</span>`;

        // Render modal
        const modalHtml = `
            <div class="trade-modal-overlay" onclick="closeTradeModal()">
                <div class="trade-modal-content" onclick="event.stopPropagation()">
                    <div class="trade-modal-header">
                        <h2>Trade #${trade.sequence_number || '?'} ${modeBadge} - ${(trade.analysis_metadata?.side || trade.bucketType || 'UNKNOWN').toUpperCase()} ${trade.analysis_metadata?.quantity || trade.quantity || 0} shares</h2>
                        <button class="modal-close-btn" onclick="closeTradeModal()">✕</button>
                    </div>

                    <div class="trade-modal-body">
                        <!-- Stock Position Section -->
                        <div class="modal-section">
                            <h3>Stock Position</h3>
                            <div class="trade-details-grid">
                                <div class="detail-row">
                                    <span class="label">Entry:</span>
                                    <span class="value">$${trade.entryPrice?.toFixed(2) || 'N/A'} @ ${formatTime(trade.entryTime || trade.analysis_metadata?.entry_time)} (Order: ${effectiveEntryOrderId || 'N/A'})</span>
                                </div>
                                <div class="detail-row">
                                    <span class="label">Exit:</span>
                                    <span class="value">$${trade.exitPrice?.toFixed(2) || 'N/A'} @ ${formatTime(trade.exitTime || trade.analysis_metadata?.exit_time)} (Order: ${trade.exitOrderId || 'N/A'})</span>
                                </div>
                                <div class="detail-row">
                                    <span class="label">Stock P&L:</span>
                                    <span class="value ${(trade.stock_pnl || 0) >= 0 ? 'profit' : 'loss'}">
                                        ${(trade.stock_pnl || 0) >= 0 ? '+' : ''}$${Math.abs(trade.stock_pnl || 0).toFixed(2)}
                                    </span>
                                </div>
                            </div>
                        </div>

                        <!-- Option Events Section -->
                        ${optionEvents.length > 0 ? renderOptionEventsSection(optionEvents) : ''}
                        ${optionEventsUnavailable ? `<div class="modal-section modal-warning"><h3>Option Events Unavailable</h3><p>Option events could not be loaded for this trade (entry order ${effectiveEntryOrderId}). The P&amp;L below is stock-only and may omit option premium.</p></div>` : ''}

                        <!-- Summary Section -->
                        <div class="modal-section modal-summary">
                            <h3>Summary</h3>
                            <div class="summary-grid">
                                <div class="summary-row">
                                    <span class="label">Stock P&L:</span>
                                    <span class="value">${(trade.stock_pnl || 0) >= 0 ? '+' : ''}$${Math.abs(trade.stock_pnl || 0).toFixed(2)}</span>
                                </div>
                                ${optionPnlFromEvents !== 0 ? `
                                    <div class="summary-row">
                                        <span class="label">Option P&L:</span>
                                        <span class="value">${optionPnlFromEvents >= 0 ? '+' : ''}$${Math.abs(optionPnlFromEvents).toFixed(2)} (${getUniqueOptionCount(optionEvents)} ${getUniqueOptionCount(optionEvents) === 1 ? 'call' : 'calls'})</span>
                                    </div>
                                ` : ''}
                                <div class="summary-row total">
                                    <span class="label">Total P&L:</span>
                                    ${(() => { const totalPnl = (trade.stock_pnl || trade.profitLoss || 0) + optionPnlFromEvents; return `<span class="value ${totalPnl >= 0 ? 'profit' : 'loss'}">${totalPnl >= 0 ? '+' : ''}$${Math.abs(totalPnl).toFixed(2)}</span>`; })()}
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        `;

        document.body.insertAdjacentHTML('beforeend', modalHtml);
        document.body.style.cursor = 'default';

    } catch (error) {
        console.error('Error showing trade details:', error);
        document.body.style.cursor = 'default';
        alert(`❌ Error Loading Trade Details\n\n${error.message}\n\nPlease check:\n• Browser console for detailed error\n• Network tab for failed API calls\n• Dashboard backend logs`);
    }
}

/**
 * Close trade details modal
 */
function closeTradeModal() {
    const modal = document.querySelector('.trade-modal-overlay');
    if (modal) {
        modal.remove();
    }
}

/**
 * Render option events section
 */
function renderOptionEventsSection(events) {
    // Group events by option contract (strike + expiration)
    const groupedEvents = groupOptionEvents(events);

    let html = `
        <div class="modal-section option-events-section">
            <h3>Option Events Timeline</h3>
            <div class="option-events-container">
    `;

    groupedEvents.forEach((group, index) => {
        const callNumber = index + 1;
        const strike = group[0].strike;
        const expiration = formatDate(group[0].expiration);

        // Calculate net P&L for this option
        const netPnl = group.reduce((sum, event) => sum + (event.premium || 0), 0);

        html += `
            <div class="option-group">
                <div class="option-group-header">
                    <span class="option-label">📅 Call #${callNumber} - $${strike.toFixed(2)} strike (exp ${expiration})</span>
                </div>
                <table class="option-events-table">
                    <thead>
                        <tr>
                            <th>Time</th>
                            <th>Action</th>
                            <th>Price</th>
                            <th>Premium</th>
                            <th>Stock Price</th>
                            <th>Order ID</th>
                        </tr>
                    </thead>
                    <tbody>
        `;

        group.forEach(event => {
            const action = getEventAction(event.event_type, event);
            const isRoll = event.event_type === 'roll' || event.event_type === 'option_roll';
            const displayPremium = isRoll
                ? (event.net_credit_realized !== undefined ? event.net_credit_realized * 100 : (event.premium || 0))
                : (event.premium || 0);
            const premiumClass = displayPremium >= 0 ? 'profit' : 'loss';
            const priceDisplay = isRoll && event.net_credit_realized !== undefined
                ? `$${event.net_credit_realized.toFixed(2)}/sh`
                : `$${(Math.abs(event.premium || 0) / 100).toFixed(2)}`;
            const orderIdDisplay = isRoll
                ? (event.rolls_count ? `Roll #${event.rolls_count}` : (event.option_order_id || 'N/A'))
                : (event.option_order_id || 'N/A');

            html += `
                <tr class="option-event-row ${event.event_type}">
                    <td class="time">${formatTime(event.timestamp)}</td>
                    <td class="action">${action.icon} ${action.label}</td>
                    <td class="price">${priceDisplay}</td>
                    <td class="premium ${premiumClass}">
                        ${displayPremium >= 0 ? '+' : ''}$${displayPremium.toFixed(2)}
                    </td>
                    <td class="stock-price">$${event.stock_price_at_event?.toFixed(2) || 'N/A'}</td>
                    <td class="order-id">${orderIdDisplay}</td>
                </tr>
            `;
        });

        html += `
                    </tbody>
                </table>
                <div class="option-group-footer">
                    <span class="net-label">Net P&L:</span>
                    <span class="net-value ${netPnl >= 0 ? 'profit' : 'loss'}">
                        ${netPnl >= 0 ? '+' : ''}$${netPnl.toFixed(2)}
                    </span>
                </div>
            </div>
        `;
    });

    html += `
            </div>
        </div>
    `;

    return html;
}

/**
 * Group option events by contract (strike + expiration)
 */
function groupOptionEvents(events) {
    const groups = {};

    events.forEach(event => {
        const strike = event.strike ?? event.sto_strike ?? event.btc_strike ?? 0.0;
        const expiration = event.expiration ?? event.sto_expiry ?? event.btc_expiry ?? '';
        const key = `${strike}_${expiration}`;
        if (!groups[key]) {
            groups[key] = [];
        }
        groups[key].push(event);
    });

    // Sort each group by timestamp
    Object.values(groups).forEach(group => {
        group.sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp));
    });

    return Object.values(groups);
}

/**
 * Get display info for event type
 */
function getEventAction(eventType, event = null) {
    if (eventType === 'roll' || eventType === 'option_roll') {
        if (event && event.roll_state === 'ROLL_FAILED') {
            const reason = event.failure_reason ? ` (${event.failure_reason})` : '';
            return { icon: '⚠️', label: `ROLL FAILED${reason}` };
        }
        return { icon: '🔄', label: 'ROLL' };
    }
    if (eventType === 'buyback_failed' || eventType === 'option_buyback_failed') {
        const reason = event?.failure_reason ? ` (${event.failure_reason})` : '';
        return { icon: '⚠️', label: `BUYBACK FAILED${reason}` };
    }
    const actions = {
        'sell': { icon: '📈', label: 'SELL' },
        'buyback': { icon: '📉', label: 'BUY' },
        'option_assignment': { icon: '📌', label: 'ASSIGNED' },
        'option_expiration': { icon: '⏰', label: 'EXPIRED' }
    };
    return actions[eventType] || { icon: '?', label: eventType.toUpperCase() };
}


/**
 * Count unique option contracts (by strike + expiration)
 */
function getUniqueOptionCount(events) {
    if (!events || events.length === 0) return 0;
    const unique = new Set();
    events.forEach(event => {
        const key = `${event.strike}_${event.expiration}`;
        unique.add(key);
    });
    return unique.size;
}

/**
 * Format time (HH:MM AM/PM)
 */
function formatTime(timestamp) {
    if (!timestamp) return 'N/A';
    const date = new Date(timestamp);
    return date.toLocaleTimeString('en-US', {
        hour: 'numeric',
        minute: '2-digit',
        hour12: true
    });
}

/**
 * Format date (MM/DD from YYYYMMDD)
 */
function formatDate(dateString) {
    if (!dateString) return 'N/A';
    // Format: YYYYMMDD → MM/DD
    const month = dateString.substring(4, 6);
    const day = dateString.substring(6, 8);
    return `${month}/${day}`;
}

/**
 * Cleanup on page unload
 */
window.addEventListener('beforeunload', () => {
    if (updateTimer) {
        clearInterval(updateTimer);
    }
});

// Orders table will be initialized by periodic updates (no need for setTimeout)
