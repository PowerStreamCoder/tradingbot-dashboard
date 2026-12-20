"""
StockPicker Core Logic
Extracted from standalone app.py - news fetching, ranking, and fundamental scoring

All logic preserved from original:
- News sources: NewsAPI, X/Twitter, Polygon/Benzinga (all optional)
- Ranking: Google Gemini LLM or heuristic fallback (LLM optional)
- Fundamental scoring: SEC EDGAR + Yahoo Finance + Alpha Vantage (AV optional)
- Composite scoring: 60% explosiveness + 40% fundamentals

Key Features:
- All external APIs are optional (graceful degradation)
- Works with zero paid APIs (SEC EDGAR and Yahoo Finance are free)
- Rate limiting for SEC API compliance (10 req/sec)
- Comprehensive error handling with automatic fallbacks
"""

import os
import re
import json
import time
import requests
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from typing import List, Dict, Any, Optional, Tuple
from collections import deque
import logging

logger = logging.getLogger(__name__)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # pragma: no cover
    pass

UTC = timezone.utc

# =============================================================================
# CONFIGURATION CONSTANTS
# =============================================================================

# API Endpoints
NEWSAPI_URL = 'https://newsapi.org/v2/everything'
X_RECENT_URL = 'https://api.x.com/2/tweets/search/recent'
POLYGON_BENZINGA_URL = 'https://api.polygon.io/benzinga/v1/news'
FINNHUB_NEWS_URL = 'https://finnhub.io/api/v1/news'
ALPHAVANTAGE_NEWS_URL = 'https://www.alphavantage.co/query'
GEMINI_BASE_URL = 'https://generativelanguage.googleapis.com/v1beta/models'
SEC_TICKER_URL = 'https://www.sec.gov/files/company_tickers.json'
YF_QUOTE_SUMMARY = 'https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ticker}'
ALPHA_VANTAGE_URL = 'https://www.alphavantage.co/query'

# Scoring thresholds - extracted as constants for maintainability
EXPLOSIVENESS_THRESHOLD = 7.5  # Minimum explosiveness score to consider a pick
BASELINE_FUNDAMENTAL_SCORE = 50.0  # Starting score (neutral)

# Legacy weights (kept for backward compatibility)
EXPLOSIVENESS_WEIGHT = 0.60  # 60% weight in composite score
FUNDAMENTAL_WEIGHT = 0.40  # 40% weight in composite score

# Market-regime conditioning (2026-12-20): SPY 50/200-day trend tilts picks
# the same way the trading bots' macro regime gates entry quality. In a BEAR
# market only stronger catalysts qualify and non-defensive names are
# penalized; in a BULL market confirmed uptrends get a momentum tilt.
# Tilt values are operator priors (no A/B yet) — every pick is stamped with
# its regime + adjustment so feedback_engine can recalibrate per regime.
MARKET_BENCHMARK_SYMBOL = "SPY"
MARKET_REGIME_CACHE_TTL_SECONDS = 3600.0
REGIME_BEAR_THRESHOLD_BUMP = 1.0      # explosiveness bar 7.5 -> 8.5 in BEAR
REGIME_BULL_UPTREND_TILT = 1.10       # composite boost: BULL + uptrend persistence
REGIME_BEAR_PENALTY = 0.85            # composite penalty: BEAR, non-defensive
REGIME_BEAR_DOWNTREND_EXTRA = 0.9     # additional penalty: BEAR + downtrend persistence

# Regime-discovery track (2026-12-20): generate NEW candidates from the
# regime itself — relative-strength/growth leaders in BULL, defensive
# quality compounders in BEAR — over the existing SECTOR_TO_CANDIDATES
# growth universe. Disable with STOCKPICKER_REGIME_DISCOVERY=0.
REGIME_DISCOVERY_ENABLED = os.getenv("STOCKPICKER_REGIME_DISCOVERY", "1").strip().lower() not in ("0", "false", "no", "")
REGIME_DISCOVERY_TOP_N = 5
REGIME_DISCOVERY_MIN_SCORE = 60.0     # normalized fundamental score floor
REGIME_DISCOVERY_BULL_MIN_REV_YOY = 0.15
REGIME_DISCOVERY_BEAR_MIN_OP_MARGIN = 0.10

# 8-Factor Scoring Model Weights
EXPLOSIVENESS_WEIGHT_8F = 5.0      # News explosiveness
RELATIVE_VOLUME_WEIGHT = 4.0       # Trading volume vs average
PRICE_CONF_1D_WEIGHT = 50.0        # 1-day price momentum (highest weight)
FUNDAMENTALS_WEIGHT_8F = 40.0      # Financial metrics
ANALYST_VIEWS_WEIGHT = 40.0        # Analyst recommendations
INSIDER_BUYS_WEIGHT = 30.0         # Insider Form 4 transactions
CONGRESS_BUYS_WEIGHT = 20.0        # Congressional STOCK Act transactions
GROWTH_QUALITY_WEIGHT = 40.0       # Revenue growth + margin quality
PERSISTENCE_WEIGHT = 15.0          # Moving average trend

# Search terms for catalyst detection (from original app.py)
SEARCH_TERMS = [
    'AI compute', 'chip foundry', 'oil prices', 'FDA approval', 'tariffs',
    'earnings surprise', 'merger acquisition', 'guidance raise', 'short report',
    'activist investor', 'cybersecurity breach', 'drug trial', 'robotics',
    'data center', 'cloud demand', 'China export controls', 'rate cut',
    'inflation', 'jobs report', 'Middle East', 'OPEC', 'bank capital',
    'autonomous driving'
]

# Industry to candidate tickers mapping (from original app.py)
# Each industry has 4 small-cap candidates for multibagger potential
SECTOR_TO_CANDIDATES = {
    'AI/Cloud Infrastructure': ['NBIS', 'CORE', 'CRWV', 'SMCI'],
    'Semiconductors/Foundry': ['AMKR', 'AEHR', 'ONTO', 'UCTT'],
    'Humanoid Robotics/Automation': ['RR', 'SYM', 'SERV', 'OUST'],
    'Energy/Tanker Shipping': ['FRO', 'TNK', 'INSW', 'NAT'],
    'Consumer Tech Supply Chain': ['SWKS', 'QRVO', 'OLED', 'COHU'],
    'Biotech/MedTech': ['RXRX', 'CRNX', 'VKTX', 'TMDX'],
    'Cybersecurity': ['S', 'RPD', 'TENB', 'CYBR'],
    'Defense/Aerospace': ['KTOS', 'AVAV', 'RDW', 'PL'],
    'Financials/Fintech': ['SOFI', 'HOOD', 'UPST', 'AFRM'],
}

# Market cap filters for small-cap focus
MULTIBAGGER_MIN_MCAP = float(os.getenv('MULTIBAGGER_MIN_MCAP', 300000000))  # $300M
MULTIBAGGER_MAX_MCAP = float(os.getenv('MULTIBAGGER_MAX_MCAP', 10000000000))  # $10B

# =============================================================================
# DATA MODELS
# =============================================================================

@dataclass
class NewsItem:
    """
    Represents a single news item from any source.

    Attributes:
        source_type: Source identifier ('newsapi', 'x', 'benzinga')
        source_name: Human-readable source name
        published_at: ISO timestamp of publication
        headline: News headline/title
        summary: Brief summary or full text
        url: Link to original article
        engagement: Engagement metric (likes, retweets, etc.)
        tickers: Comma-separated ticker symbols mentioned
        raw_json: Original JSON response for debugging
    """
    source_type: str
    source_name: str
    published_at: str
    headline: str
    summary: str
    url: str
    engagement: float
    tickers: str
    raw_json: str


# =============================================================================
# UTILITY FUNCTIONS
# =============================================================================

def env(name: str, default=None):
    """
    Get environment variable with optional default.

    Args:
        name: Environment variable name
        default: Default value if not set

    Returns:
        Environment variable value or default
    """
    return os.getenv(name, default)


def now_utc():
    """Get current time in UTC timezone."""
    return datetime.now(UTC)


def iso(dt):
    """
    Convert datetime to ISO 8601 string.

    Args:
        dt: datetime object

    Returns:
        ISO formatted string in UTC (e.g., "2026-08-12T14:30:00+00:00")
    """
    return dt.astimezone(UTC).replace(microsecond=0).isoformat()


def safe_get(url, headers=None, params=None, timeout=30):
    """
    Make HTTP GET request with error handling.

    Args:
        url: Target URL
        headers: Optional HTTP headers dict
        params: Optional query parameters dict
        timeout: Request timeout in seconds (default 30)

    Returns:
        JSON response as dict

    Raises:
        requests.HTTPError: If request fails
    """
    r = requests.get(url, headers=headers or {}, params=params or {}, timeout=timeout)
    r.raise_for_status()
    return r.json()


def sec_headers():
    """
    Generate headers for SEC EDGAR API requests.
    SEC requires a valid User-Agent with contact information.

    Returns:
        Dict with required headers
    """
    ua = env('SEC_USER_AGENT')
    if not ua or 'example.com' in ua:
        ua = 'TradingBotDashboard/1.0 tradingbot-admin@internal.local'
    return {'User-Agent': ua, 'Accept-Encoding': 'gzip, deflate'}


# =============================================================================
# RATE LIMITING (SEC API Compliance)
# =============================================================================

# Track API call timestamps for rate limiting
# SEC allows 10 requests per second per IP
_api_call_times = deque(maxlen=10)


def rate_limited_get(url, headers=None, timeout=30):
    """
    Make rate-limited GET request (SEC API: 10 requests/second).

    Automatically sleeps if we've made 10 requests in the last second
    to comply with SEC EDGAR API rate limits.

    Args:
        url: Target URL
        headers: Optional HTTP headers
        timeout: Request timeout in seconds

    Returns:
        requests.Response object

    Note:
        This implements a sliding window rate limiter for SEC API compliance.
        See: https://www.sec.gov/os/accessing-edgar-data
    """
    # Check if we need to slow down
    if len(_api_call_times) == 10:
        # Calculate time since oldest call
        time_since_oldest = time.time() - _api_call_times[0]
        if time_since_oldest < 1.0:
            # Sleep to stay under 10 req/sec
            sleep_time = 1.0 - time_since_oldest
            logger.debug(f"Rate limiting: sleeping {sleep_time:.2f}s")
            time.sleep(sleep_time)

    # Record this call
    _api_call_times.append(time.time())

    # Make the request
    return requests.get(url, headers=headers or {}, timeout=timeout)


# =============================================================================
# NEWS FETCHING (Optional External APIs)
# =============================================================================

def fetch_newsapi(since_iso: str) -> List[NewsItem]:
    """
    Fetch news from NewsAPI.org (OPTIONAL - requires NEWSAPI_KEY).

    NewsAPI provides curated news articles from various sources.
    Free tier: 100 requests/day, 1-month delay
    Paid tier: $449/month for current news

    Args:
        since_iso: ISO timestamp to fetch news from (e.g., "2026-08-11T00:00:00Z")

    Returns:
        List of NewsItem objects (empty list if API key not set or on error)

    API Docs: https://newsapi.org/docs/endpoints/everything
    """
    api_key = env('NEWSAPI_KEY')
    if not api_key:
        logger.info("NewsAPI key not set, skipping this news source")
        return []

    try:
        # Build search query from first 12 search terms (API limit)
        q = ' OR '.join([f'"{t}"' if ' ' in t else t for t in SEARCH_TERMS[:12]])

        data = safe_get(NEWSAPI_URL, params={
            'q': q,
            'from': since_iso,
            'language': 'en',
            'sortBy': 'popularity',
            'pageSize': 50,  # Max results per request
            'apiKey': api_key
        })

        items = []
        for a in data.get('articles', []):
            items.append(NewsItem(
                source_type='newsapi',
                source_name=(a.get('source') or {}).get('name', 'unknown'),
                published_at=a.get('publishedAt', ''),
                headline=a.get('title') or '',
                summary=a.get('description') or '',
                url=a.get('url') or '',
                engagement=0.0,  # NewsAPI doesn't provide engagement metrics
                tickers='',  # Will be extracted later if needed
                raw_json=json.dumps(a)
            ))

        logger.info(f"Fetched {len(items)} items from NewsAPI")
        return items

    except Exception as e:
        logger.warning(f"Failed to fetch from NewsAPI: {e}")
        return []  # Graceful degradation - return empty list


def fetch_x_recent() -> List[NewsItem]:
    """
    Fetch recent tweets from X/Twitter API (OPTIONAL - requires X_BEARER_TOKEN).

    X API v2 provides access to recent tweets with engagement metrics.
    Free tier: 50 requests/month
    Basic tier: $100/month for 10K requests

    Args:
        None (fetches last ~50 tweets matching criteria)

    Returns:
        List of NewsItem objects (empty list if token not set or on error)

    API Docs: https://developer.twitter.com/en/docs/twitter-api/tweets/search/api-reference
    """
    bearer = env('X_BEARER_TOKEN')
    if not bearer:
        logger.info("X Bearer token not set, skipping Twitter news source")
        return []

    try:
        # Build query for finance-related tweets
        # Excludes retweets to focus on original content
        query = '(stocks OR earnings OR FDA OR merger OR tariffs OR oil OR AI OR semiconductors) lang:en -is:retweet'

        data = safe_get(X_RECENT_URL, headers={'Authorization': f'Bearer {bearer}'}, params={
            'query': query,
            'max_results': 50,
            'tweet.fields': 'created_at,public_metrics,author_id',
            'expansions': 'author_id',
            'user.fields': 'username,name,public_metrics,verified'
        })

        # Build user lookup map
        user_map = {u['id']: u for u in data.get('includes', {}).get('users', [])}
        items = []

        for t in data.get('data', []):
            # Calculate engagement score (weighted: retweets > likes > replies)
            pm = t.get('public_metrics', {})
            engagement = float(
                pm.get('like_count', 0) +
                2 * pm.get('repost_count', 0) +  # Retweets weighted 2x
                0.5 * pm.get('reply_count', 0)    # Replies weighted 0.5x
            )

            # Get author info
            author = user_map.get(t.get('author_id', ''), {})
            source_name = author.get('username') or author.get('name') or 'x'

            # Extract ticker symbols from tweet text ($SYMBOL format)
            text_body = t.get('text', '')
            tickers = ','.join(sorted(set(re.findall(r'\$([A-Z]{1,5})', text_body))))

            items.append(NewsItem(
                source_type='x',
                source_name=source_name,
                published_at=t.get('created_at', ''),
                headline=(text_body[:220]).replace('\n', ' '),  # First 220 chars as headline
                summary=text_body,
                url=f"https://x.com/{source_name}/status/{t.get('id')}",
                engagement=engagement,
                tickers=tickers,
                raw_json=json.dumps(t)
            ))

        logger.info(f"Fetched {len(items)} items from X/Twitter")
        return items

    except Exception as e:
        logger.warning(f"Failed to fetch from X/Twitter: {e}")
        return []  # Graceful degradation


def fetch_polygon_benzinga(since_date: str) -> List[NewsItem]:
    """
    Fetch news from Polygon.io's Benzinga feed (OPTIONAL - requires POLYGON_API_KEY).

    Polygon provides curated financial news from Benzinga.
    Free tier: 5 requests/minute
    Starter tier: $99/month

    Args:
        since_date: Date to fetch news from (format: "YYYY-MM-DD")

    Returns:
        List of NewsItem objects (empty list if API key not set or on error)

    API Docs: https://polygon.io/docs/stocks/get_v1_news
    """
    api_key = env('POLYGON_API_KEY')
    if not api_key:
        logger.info("Polygon API key not set, skipping Benzinga news source")
        return []

    try:
        data = safe_get(POLYGON_BENZINGA_URL, params={
            'published_utc.gte': since_date,
            'limit': 50,
            'apiKey': api_key
        })

        # Handle response format (can be dict with 'results' or direct list)
        results = data.get('results', data if isinstance(data, list) else [])
        items = []

        for a in results:
            # Calculate engagement from channels and tickers mentioned
            engagement = float(
                len(a.get('channels') or []) +
                len(a.get('tickers') or [])
            )

            items.append(NewsItem(
                source_type='benzinga',
                source_name='Benzinga/Polygon',
                published_at=a.get('published_utc', ''),
                headline=a.get('title') or '',
                summary=a.get('summary') or '',
                url=a.get('article_url') or a.get('url') or '',
                engagement=engagement,
                tickers=','.join(a.get('tickers') or []),
                raw_json=json.dumps(a)
            ))

        logger.info(f"Fetched {len(items)} items from Polygon/Benzinga")
        return items

    except Exception as e:
        logger.warning(f"Failed to fetch from Polygon/Benzinga: {e}")
        return []  # Graceful degradation


def fetch_finnhub_news(since_iso: str) -> List[NewsItem]:
    """
    Fetch news from Finnhub (real-time market & catalyst news).

    Finnhub provides market news with free tier (60 calls/min).
    Fetches latest articles across general and merger categories,
    filtering by publication timestamp.

    Args:
        since_iso: ISO timestamp to fetch news from

    Returns:
        List of NewsItem objects (empty list if API key not set or on error)

    API Docs: https://finnhub.io/docs/api/market-news
    """
    api_key = env('FINNHUB_API_KEY')
    if not api_key:
        logger.info("Finnhub API key not set, skipping Finnhub news source")
        return []

    try:
        # Convert ISO timestamp to Unix timestamp (Finnhub uses Unix time)
        from_dt = datetime.fromisoformat(since_iso.replace('Z', '+00:00'))
        from_unix = int(from_dt.timestamp())

        # In Finnhub API, minId is the article ID sequence (default 0), NOT a unix timestamp.
        # We fetch latest general and merger news with minId=0, then filter by datetime in python.
        categories = ['general', 'merger']
        raw_articles = []
        seen_ids = set()

        for category in categories:
            try:
                data = safe_get(FINNHUB_NEWS_URL, params={
                    'category': category,
                    'minId': 0,
                    'token': api_key
                })
                cat_results = data if isinstance(data, list) else []
                for a in cat_results:
                    art_id = a.get('id')
                    h_key = (a.get('headline') or a.get('url') or '').strip().lower()
                    if art_id is not None and art_id in seen_ids:
                        continue
                    if art_id is None and h_key and h_key in seen_ids:
                        continue
                    if art_id is not None:
                        seen_ids.add(art_id)
                    elif h_key:
                        seen_ids.add(h_key)
                    raw_articles.append(a)
            except Exception as cat_err:
                logger.warning(f"Failed to fetch Finnhub category '{category}': {cat_err}")

        items = []
        for article in raw_articles:
            pub_unix = article.get('datetime')
            # If datetime is provided, filter out articles older than our lookback window
            if pub_unix is not None:
                try:
                    if float(pub_unix) < from_unix:
                        continue
                    pub_iso = datetime.fromtimestamp(float(pub_unix), UTC).isoformat()
                except Exception:
                    pub_iso = str(pub_unix)
            else:
                pub_iso = datetime.now(UTC).isoformat()

            headline = article.get('headline', '') or ''
            summary = article.get('summary', '') or ''
            if not headline and not summary:
                continue

            # Calculate engagement from related symbols count
            engagement = float(len(article.get('related', '').split(',')) if article.get('related') else 0)

            items.append(NewsItem(
                source_type='finnhub',
                source_name='Finnhub',
                published_at=pub_iso,
                headline=headline,
                summary=summary,
                url=article.get('url', ''),
                engagement=engagement,
                tickers=article.get('related', ''),  # Comma-separated tickers
                raw_json=json.dumps(article)
            ))

        logger.info(f"Fetched {len(items)} items from Finnhub (categories: {categories})")
        return items

    except Exception as e:
        logger.warning(f"Failed to fetch from Finnhub: {e}")
        return []  # Graceful degradation


def get_finnhub_insider_trades(ticker: str) -> Dict[str, Any]:
    """
    Get insider trading activity from Finnhub (OPTIONAL - requires FINNHUB_API_KEY).

    Returns cluster buying/selling signals from SEC Form 4 filings with asymmetric
    quantitative weighting (open-market purchases carry higher conviction than sales).

    Args:
        ticker: Stock symbol (e.g., "AAPL")

    Returns:
        Dict with:
        - insider_score: -30 to +30 (based on INSIDER_BUYS_WEIGHT)
        - net_transactions: Number of buys minus sells (last 30 days)
        - total_value: Dollar value of net transactions
        - buy_value: Dollar value of purchases
        - sell_value: Dollar value of sales
        - distinct_buyers: Number of distinct purchasing insiders
        - distinct_sellers: Number of distinct selling insiders
        - reason: Explanation string with (+X.X) or (-X.X)

    API Docs: https://finnhub.io/docs/api/insider-transactions
    """
    api_key = env('FINNHUB_API_KEY')
    if not api_key:
        return {
            'insider_score': 0.0,
            'net_transactions': 0,
            'total_value': 0,
            'buy_value': 0,
            'sell_value': 0,
            'distinct_buyers': 0,
            'distinct_sellers': 0,
            'reason': 'Finnhub key not set (0.0)',
        }

    try:
        # Fetch last 30 days of insider transactions
        from_date = (datetime.now(UTC) - timedelta(days=30)).strftime('%Y-%m-%d')

        data = safe_get('https://finnhub.io/api/v1/stock/insider-transactions', params={
            'symbol': ticker,
            'from': from_date,
            'token': api_key
        })

        transactions = data.get('data', []) if isinstance(data, dict) else []

        net_shares = 0
        net_value = 0
        buy_shares = 0
        buy_value = 0.0
        sell_shares = 0
        sell_value = 0.0
        buyers = set()
        sellers = set()

        for t in transactions:
            change = t.get('change', 0) or 0
            price = t.get('transactionPrice', 0) or 0
            val = t.get('transactionValue') or (abs(change) * price)
            val = float(val) if val else 0.0
            code = str(t.get('transactionCode', '')).upper()
            name = str(t.get('name', 'insider')).strip()

            if code == 'P':  # Open Market Purchase (pure conviction)
                buy_shares += abs(change)
                buy_value += val
                net_shares += abs(change)
                net_value += val
                if name:
                    buyers.add(name)
            elif code in ['A', 'M']:  # Grant / Option Exercise
                net_shares += abs(change)
                net_value += val
            elif code == 'S':  # Open Market Sale
                sell_shares += abs(change)
                sell_value += val
                net_shares -= abs(change)
                net_value -= val
                if name:
                    sellers.add(name)

        distinct_buyers = len(buyers)
        distinct_sellers = len(sellers)
        cluster_multiplier = 1.0 + 0.30 * max(0, distinct_buyers - 1)

        # Quantitative Asymmetric Scoring
        if buy_shares > 100000 or buy_value >= 500000 or (buy_shares >= 25000 and distinct_buyers >= 2):
            insider_score = min(INSIDER_BUYS_WEIGHT, round(INSIDER_BUYS_WEIGHT * 0.8 * cluster_multiplier, 1))
            val_str = f"${buy_value/1e6:.1f}M" if buy_value >= 1e6 else f"${buy_value/1e3:.0f}k"
            reason = f'cluster_buying: {buy_shares:,} shares ({val_str}, {distinct_buyers} buyers) (+{insider_score:.1f})'
        elif buy_shares > 10000 or buy_value >= 50000:
            # Cap at the factor weight: cluster_multiplier grows with the
            # number of distinct buyers, so an uncapped value here could add
            # far more points than the factor's weight (and exceed the
            # normalization denominator).
            insider_score = min(INSIDER_BUYS_WEIGHT, round(INSIDER_BUYS_WEIGHT * 0.5 * cluster_multiplier, 1))
            reason = f'insider_buying: {buy_shares:,} shares (+{insider_score:.1f})'
        elif buy_shares > 0:
            insider_score = round(INSIDER_BUYS_WEIGHT * 0.25, 1)
            reason = f'insider_buying: {buy_shares:,} shares (+{insider_score:.1f})'
        elif sell_value > 2000000 and distinct_sellers >= 2:
            insider_score = -round(INSIDER_BUYS_WEIGHT * 0.5, 1)
            reason = f'cluster_selling: ${sell_value/1e6:.1f}M ({distinct_sellers} sellers) ({insider_score:+.1f})'
        elif abs(net_shares) > 100000 or sell_value > 1000000:
            insider_score = -round(INSIDER_BUYS_WEIGHT * 0.3, 1)
            reason = f'insider_selling: {abs(net_shares):,} shares ({insider_score:+.1f})'
        else:
            insider_score = 0.0
            reason = f'insider_neutral: {net_shares:,} net shares (0.0)'

        return {
            'insider_score': insider_score,
            'net_transactions': net_shares,
            'total_value': net_value,
            'buy_value': buy_value,
            'sell_value': sell_value,
            'distinct_buyers': distinct_buyers,
            'distinct_sellers': distinct_sellers,
            'reason': reason
        }

    except Exception as e:
        logger.warning(f"Failed to fetch insider data for {ticker}: {e}")
        return {
            'insider_score': 0.0,
            'net_transactions': 0,
            'total_value': 0,
            'buy_value': 0,
            'sell_value': 0,
            'distinct_buyers': 0,
            'distinct_sellers': 0,
            'reason': f'Error: {str(e)[:40]} (0.0)'
        }


def fetch_alphavantage_news(since_iso: str) -> List[NewsItem]:
    """
    Fetch news with sentiment from Alpha Vantage (FREE TIER - preferred over Finnhub).

    Alpha Vantage provides news with sentiment scores and relevance ratings.
    Free tier: 25 requests/day (generous for news scanning)

    Args:
        since_iso: ISO timestamp to fetch news from

    Returns:
        List of NewsItem objects (empty list if API key not set or on error)

    API Docs: https://www.alphavantage.co/documentation/#news-sentiment
    """
    api_key = env('ALPHAVANTAGE_API_KEY')
    if not api_key:
        logger.info("Alpha Vantage API key not set, skipping Alpha Vantage news source")
        return []

    try:
        # Alpha Vantage News Sentiment API
        # By default omitting 'topics' returns all latest market news sorted by recency
        params = {
            'function': 'NEWS_SENTIMENT',
            'limit': 50,  # Max 50 articles per request
            'sort': 'LATEST',
            'apikey': api_key
        }

        data = safe_get(ALPHAVANTAGE_NEWS_URL, params=params)
        if isinstance(data, dict) and ('Information' in data or 'Note' in data):
            logger.warning(f"Alpha Vantage rate limit reached in news: {data.get('Information') or data.get('Note')}")
            return []

        items = []
        feed = data.get('feed', []) if isinstance(data, dict) else []

        # Parse timestamp to filter by recency
        from_dt = datetime.fromisoformat(since_iso.replace('Z', '+00:00'))

        for article in feed:
            # Parse article timestamp
            time_published = article.get('time_published', '')
            try:
                # Format: "20231201T120000" → ISO format
                if len(time_published) >= 15:
                    article_dt = datetime.strptime(time_published[:15], '%Y%m%dT%H%M%S').replace(tzinfo=UTC)

                    # Skip if older than our time window
                    if article_dt < from_dt:
                        continue
            except (ValueError, AttributeError):
                # If parsing fails, include the article anyway
                pass

            # Calculate engagement from sentiment scores
            try:
                sentiment_score = float(article.get('overall_sentiment_score', 0) or 0)
            except (ValueError, TypeError):
                sentiment_score = 0.0

            # Extract tickers mentioned
            ticker_sentiment = article.get('ticker_sentiment', [])
            tickers = ','.join([t.get('ticker', '') for t in ticker_sentiment if t.get('ticker')])

            # Engagement = combination of sentiment magnitude + number of tickers
            engagement = abs(sentiment_score) * 10 + len(ticker_sentiment)

            items.append(NewsItem(
                source_type='alphavantage',
                source_name='Alpha Vantage',
                published_at=time_published,
                headline=article.get('title', ''),
                summary=article.get('summary', ''),
                url=article.get('url', ''),
                engagement=engagement,
                tickers=tickers,
                raw_json=json.dumps(article)
            ))

        logger.info(f"Fetched {len(items)} items from Alpha Vantage News Sentiment")
        return items

    except Exception as e:
        logger.warning(f"Failed to fetch from Alpha Vantage: {e}")
        return []  # Graceful degradation


def fetch_all_news(hours=24) -> List[NewsItem]:
    """
    Fetch news from all available sources with fallback priority.

    Sources:
    1. Premium sources: NewsAPI, Twitter/X, Polygon/Benzinga
    2. Primary reliable market news: Finnhub (free tier: 60 calls/min)
    3. Sentiment fallback: Alpha Vantage (25 calls/day)

    All sources are optional - works with any combination configured.

    Args:
        hours: Number of hours to look back (default 24)

    Returns:
        List of NewsItem objects from all successful sources

    Note:
        If no API keys are configured, returns empty list (not an error).
        The caller should handle empty results gracefully.
    """
    since_dt = now_utc() - timedelta(hours=hours)
    since_iso = iso(since_dt)
    since_date = since_dt.date().isoformat()

    logger.info(f"Fetching news from last {hours} hours (since {since_iso})")

    news_items = []
    # Fetch from premium sources first (each returns [] if not configured)
    news_items.extend(fetch_newsapi(since_iso))
    news_items.extend(fetch_x_recent())
    news_items.extend(fetch_polygon_benzinga(since_date))

    # Finnhub provides reliable live market and merger news
    if env('FINNHUB_API_KEY'):
        news_items.extend(fetch_finnhub_news(since_iso))

    # Free tier fallback if primary sources returned nothing
    if not news_items and env('ALPHAVANTAGE_API_KEY'):
        logger.info("No results from primary sources - trying Alpha Vantage fallback")
        news_items.extend(fetch_alphavantage_news(since_iso))

    # Deduplicate items by headline
    deduped = []
    seen = set()
    for item in news_items:
        h = (item.headline or '').strip().lower()
        if h and h in seen:
            continue
        if h:
            seen.add(h)
        deduped.append(item)

    # Weekend / low volume fallback: expand lookback if sparse
    if len(deduped) < 15 and hours < 48:
        logger.info(f"Only {len(deduped)} news items found in last {hours}h - expanding lookback to 48 hours for market/weekend coverage")
        return fetch_all_news(hours=48)

    logger.info(f"Total fetched: {len(deduped)} news items from all sources")
    return deduped


# =============================================================================
# NEWS RANKING (Google Gemini LLM or Heuristic)
# =============================================================================

def build_llm_prompt(records: List[Dict]) -> str:
    """
    Build prompt for LLM-based news ranking.

    Args:
        records: List of news items as dicts

    Returns:
        Complete prompt string for Gemini API

    Note:
        Only first 40 records sent to avoid token limits (~4000 tokens).
    """
    prompt = (
        'You are a market-news ranking engine. Score each item for EXPLOSIVENESS from 0 to 10. '
        'Use 7.5+ only if clearly extraordinary by news standards. '
        'Return strict JSON list with: headline, explosiveness, industry, direct_ticker, thesis, '
        'impacted_us_tickers, rationale_short. '
        'Industries limited to AI/Cloud Infrastructure, Semiconductors/Foundry, '
        'Humanoid Robotics/Automation, Energy/Tanker Shipping, Consumer Tech Supply Chain, '
        'Biotech/MedTech, Cybersecurity, Defense/Aerospace, Financials/Fintech. '
        f'INPUT={json.dumps(records[:40], ensure_ascii=False)}'
    )
    return prompt


def heuristic_rank(records: List[Dict]) -> List[Dict]:
    """
    Rank news using keyword-based heuristic (FALLBACK when no Gemini key).

    This algorithm:
    1. Scores each news item based on industry keyword matches (with word boundaries)
    2. Identifies high-conviction catalyst keywords (M&A, contracts, FDA, breakout momentum)
    3. Maps to the most relevant industry and direct tickers
    4. Calculates explosiveness from industry density, catalyst intensity, and engagement

    Args:
        records: List of news items as dicts (headline, summary, engagement)

    Returns:
        List of ranked items with explosiveness scores (typically 5.0 - 9.5)
    """
    # Industry keyword patterns (using \b for short words to avoid substring false positives)
    keywords = {
        'AI/Cloud Infrastructure': [r'\bai\b', r'data center', r'cloud', r'\bgpu\b', r'artificial intelligence', r'machine learning', r'nvidia'],
        'Semiconductors/Foundry': [r'\bchip\b', r'semiconductor', r'foundry', r'intel', r'tsmc', r'asml', r'wafer'],
        'Humanoid Robotics/Automation': [r'robot', r'humanoid', r'automation', r'autonomous', r'robotics'],
        'Energy/Tanker Shipping': [r'\boil\b', r'brent', r'crude', r'hormuz', r'opec', r'tanker', r'lng', r'refinery'],
        'Consumer Tech Supply Chain': [r'apple', r'iphone', r'smartphone', r'display', r'consumer tech'],
        'Biotech/MedTech': [r'\bfda\b', r'clinical trial', r'drug', r'biotech', r'pharmaceutical', r'therapy', r'vaccine'],
        'Cybersecurity': [r'cyber', r'breach', r'ransomware', r'hack', r'malware'],
        'Defense/Aerospace': [r'defense', r'missile', r'military', r'satellite', r'pentagon', r'aerospace', r'warfare', r'houthi'],
        'Financials/Fintech': [r'bank', r'payment', r'fintech', r'credit', r'fed', r'interest rate', r'yield']
    }

    # General explosive market catalyst keywords
    catalyst_keywords = [
        r'merger', r'acquisition', r'acquires', r'acquired', r'takeover', r'buyout',
        r'fda approval', r'breakthrough', r'patent', r'guidance', r'contract',
        r'surge', r'soar', r'plunge', r'record', r'sanction', r'strike', r'attack',
        r'shortage', r'halt', r'deal', r'investigation', r'lawsuit', r'earnings surprise'
    ]

    out = []
    for rec in records:
        # Combine headline and summary for keyword matching
        text = (str(rec.get('headline', '')) + ' ' + str(rec.get('summary', ''))).lower()

        # Find best matching industry using regex word boundaries
        industry = 'Financials/Fintech'  # Default
        best_match_score = 0

        for ind, kws in keywords.items():
            score = sum(1 for k in kws if (bool(re.search(k, text)) if '\\b' in k else k in text))
            if score > best_match_score:
                best_match_score, industry = score, ind

        # Calculate general catalyst keyword score
        cat_score = sum(1 for ck in catalyst_keywords if (bool(re.search(ck, text)) if '\\b' in ck else ck in text))

        # Calculate explosiveness: baseline 5.0 + industry score + catalyst score + engagement
        # Score reaches 7.5+ for high-conviction catalysts with clear industry context
        total_signal = (best_match_score * 1.2) + (cat_score * 1.0)
        engagement_pts = min(1.5, rec.get('engagement', 0) / 2000)
        explosive = 5.0 + min(4.5, total_signal + engagement_pts)

        direct_ticker = (rec.get('tickers', '').split(',')[0].strip().upper() if rec.get('tickers') else '')
        impacted = list(SECTOR_TO_CANDIDATES.get(industry, [])[:4])
        if direct_ticker and direct_ticker not in impacted:
            impacted = [direct_ticker] + impacted[:3]

        out.append({
            'headline': rec.get('headline'),
            'explosiveness': round(explosive, 2),
            'industry': industry,
            'direct_ticker': direct_ticker,
            'thesis': 'Heuristic sector impact classification' if cat_score == 0 else f'Catalyst detected in {industry}',
            'impacted_us_tickers': impacted,
            'rationale_short': f'Derived from industry match ({best_match_score}), catalyst intensity ({cat_score}), and engagement proxy'
        })

    logger.info(f"Heuristic ranking completed: {len(out)} items scored")
    return out


def call_llm_rank(records: List[Dict]) -> List[Dict]:
    """
    Rank news using Google Gemini LLM (OPTIONAL - requires GEMINI_API_KEY).

    Uses gemini-2.5-flash by default (high speed, cost-effective or free tier).
    Falls back to heuristic ranking if:
    - GEMINI_API_KEY not set
    - API call fails
    - Response format invalid

    Args:
        records: List of news items as dicts

    Returns:
        List of ranked items with LLM-generated explosiveness scores

    Note:
        LLM provides more nuanced scoring (can distinguish 7.2 vs 8.5)
        and better industry categorization than heuristic approach.
    """
    api_key = env('GEMINI_API_KEY')
    if not api_key:
        logger.info("Gemini key not set, using heuristic ranking as fallback")
        return heuristic_rank(records)

    try:
        model = env('GEMINI_MODEL', 'gemini-2.5-flash')
        url = f"{GEMINI_BASE_URL}/{model}:generateContent?key={api_key}"
        headers = {'Content-Type': 'application/json'}
        payload = {
            'contents': [
                {
                    'parts': [
                        {'text': build_llm_prompt(records)}
                    ]
                }
            ],
            'generationConfig': {
                'temperature': 0.1,
                'responseMimeType': 'application/json'
            }
        }

        logger.info(f"Calling Gemini API ({model}) to rank {len(records)} news items...")
        r = requests.post(url, headers=headers, json=payload, timeout=90)
        r.raise_for_status()
        data = r.json()

        candidates = data.get('candidates', [])
        if not candidates:
            logger.warning("Gemini returned no candidates, falling back to heuristic")
            return heuristic_rank(records)

        text = candidates[0].get('content', {}).get('parts', [{}])[0].get('text', '')

        try:
            ranked = json.loads(text)
        except Exception:
            m = re.search(r'(\[.*\])', text, re.S)
            if not m:
                logger.warning("Gemini did not return JSON list, falling back to heuristic")
                return heuristic_rank(records)
            ranked = json.loads(m.group(1))

        if not isinstance(ranked, list):
            logger.warning("Gemini response is not a list, falling back to heuristic")
            return heuristic_rank(records)

        logger.info(f"Gemini ranked {len(ranked)} items successfully")
        return ranked

    except Exception as e:
        logger.warning(f"Gemini ranking failed: {e}, falling back to heuristic")
        return heuristic_rank(records)


def generate_fundamentals_picks(top_n=20) -> List[Dict]:
    """
    Generate stock picks based purely on fundamentals when no news is available.

    Strategy:
    - Score all tickers from SECTOR_TO_CANDIDATES
    - Rank by fundamental_score (revenue growth, profitability, margins)
    - Return top N candidates with highest scores

    Returns:
        List of dicts matching rank_news() output format for compatibility
    """
    candidates = []

    # Flatten all sector tickers
    all_tickers = []
    for sector, tickers in SECTOR_TO_CANDIDATES.items():
        for ticker in tickers:
            all_tickers.append({'ticker': ticker, 'sector': sector})

    logger.info(f"Scoring {len(all_tickers)} tickers based on fundamentals only...")

    scores_summary = []  # Track scores for debugging

    from concurrent.futures import ThreadPoolExecutor

    def score_ticker_item(item):
        t = item['ticker']
        sec = item['sector']
        try:
            fund_score = compute_fundamental_score(t)
            if fund_score and fund_score.get('score', 0) >= 10:
                fund_missing = sorted(list(set(fund_score.get('missing_sources', []) + ['News Catalysts'])))
                fund_warnings = fund_score.get('degradation_warnings', []) + ['News catalyst feeds returned no explosive news (explosiveness 0.0)']
                return {
                    'headline': f"Strong fundamentals in {sec}",
                    'explosiveness': 0.0,
                    'industry': sec,
                    'direct_ticker': t,
                    'impacted_us_tickers': [t],
                    'thesis': f"{t} shows solid financial metrics: {fund_score.get('fundamental_reasons', 'Good fundamentals')}",
                    'rationale_short': 'No news available - selected by fundamental analysis',
                    'news_source': 'fundamentals_only',
                    'published_at': datetime.now(UTC).isoformat(),
                    'fundamental_score': fund_score['score'],
                    'ticker': t,
                    'data_quality': 'PARTIAL',
                    'is_degraded': True,
                    'missing_sources': fund_missing,
                    'degradation_warnings': fund_warnings
                }
        except Exception as e:
            logger.warning(f"Failed to score {t}: {e}")
        return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(score_ticker_item, all_tickers))

    for cand in results:
        if cand:
            candidates.append(cand)
            scores_summary.append(f"{cand['ticker']}:{cand['fundamental_score']:.0f}")

    # Sort by fundamental score
    candidates.sort(key=lambda x: x['fundamental_score'], reverse=True)

    logger.info(f"Generated {len(candidates)} candidates from fundamentals, returning top {top_n}")
    if scores_summary:
        logger.info(f"Sample scores: {', '.join(scores_summary[:10])}")
    return candidates[:top_n]


def rank_news(news_items: List[NewsItem]) -> List[Dict]:
    """
    Rank news by explosiveness using LLM or heuristic fallback.

    This is the main entry point for news ranking.
    Automatically uses Google Gemini LLM if API key available, else heuristic.

    Args:
        news_items: List of NewsItem objects from news sources

    Returns:
        List of dicts with ranked news and metadata:
        - headline: News headline
        - explosiveness: Score 0-10 (use 7.5+ for picks)
        - industry: Mapped industry sector
        - direct_ticker: Ticker mentioned in news (if any)
        - impacted_us_tickers: Candidate tickers for this industry
        - thesis: Brief thesis for the pick
        - rationale_short: Why this score was assigned

    Note:
        Returns fundamentals-only picks if no news items provided.
    """
    if not news_items:
        logger.warning("No news available - generating picks from fundamentals only")
        return generate_fundamentals_picks(top_n=20)

    # Convert NewsItem objects to dicts for ranking
    records = []
    for item in news_items:
        records.append({
            'headline': item.headline,
            'summary': item.summary,
            'url': item.url,
            'engagement': item.engagement,
            'tickers': item.tickers,
            'source_type': item.source_type,
            'source_name': item.source_name
        })

    # Call LLM (which falls back to heuristic if needed)
    return call_llm_rank(records)


# =============================================================================
# FUNDAMENTAL SCORING (SEC EDGAR + Yahoo Finance + Alpha Vantage)
# =============================================================================

# In-memory cache for SEC ticker map (reused across calls)
_fundamental_cache = {}


def get_sec_ticker_map() -> Dict[str, str]:
    """
    Get SEC CIK to ticker mapping (cached).

    CIK (Central Index Key) is SEC's identifier for companies.
    This mapping allows us to look up financial data by ticker symbol.

    Returns:
        Dict mapping ticker (str) -> CIK (str, 10 digits zero-padded)

    Note:
        Cached after first call to avoid repeated downloads.
        See: https://www.sec.gov/files/company_tickers.json
    """
    if 'sec_ticker_map' in _fundamental_cache:
        return _fundamental_cache['sec_ticker_map']

    try:
        r = rate_limited_get(SEC_TICKER_URL, headers=sec_headers(), timeout=30)
        r.raise_for_status()
        data = r.json()

        # Build ticker -> CIK mapping
        mp = {str(v['ticker']).upper(): str(v['cik_str']).zfill(10) for v in data.values()}
        _fundamental_cache['sec_ticker_map'] = mp

        # The same payload carries the registrant title - cache it too so name
        # based lookups (e.g. USAspending recipient search) cost no extra download.
        names: Dict[str, str] = {}
        for v in data.values():
            t = str(v.get('ticker', '')).upper().strip()
            title = str(v.get('title', '')).strip()
            if t and title:
                names[t] = title
        _fundamental_cache['sec_company_names'] = names

        logger.info(f"Loaded SEC ticker map: {len(mp)} companies")
        return mp

    except Exception as e:
        logger.warning(f"Failed to fetch SEC ticker map: {e}")
        _fundamental_cache['sec_ticker_map'] = {}
        _fundamental_cache.setdefault('sec_company_names', {})
        return {}


def get_sec_company_name(ticker: str) -> str:
    """
    Resolve a ticker to its official SEC registrant name (cached).

    Returns:
        Company name, or "" when the ticker is unknown. Callers should skip
        any name based search (e.g. USAspending recipient lookups) on "" -
        searching by a bare ticker symbol fabricates matches.
    """
    try:
        get_sec_ticker_map()  # populates the name cache as a side effect
    except Exception as e:
        logger.debug(f"Could not resolve SEC company name for {ticker}: {e}")
        return ""
    return (_fundamental_cache.get('sec_company_names') or {}).get(
        str(ticker).upper().strip(), "")


def get_companyfacts_quarterly(ticker: str) -> Dict[str, List]:
    """
    Get quarterly financial facts from SEC EDGAR (FREE - no API key required).

    Fetches financial data from company's XBRL filings:
    - Revenue (last 8 quarters)
    - Net income (last 8 quarters)
    - Operating income (last 8 quarters)
    - EPS (last 8 quarters)
    - Assets (last 8 quarters)
    - Cash (last 8 quarters)

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")

    Returns:
        Dict with keys: revenue, net_income, operating_income, eps, assets, cash
        Each value is a list of quarterly data points (most recent first)

    Note:
        Rate limited to 10 requests/second per SEC API rules.
        Returns empty dict if ticker not found or on error.

    API Docs: https://www.sec.gov/edgar/sec-api-documentation
    """
    mp = get_sec_ticker_map()
    cik = mp.get(ticker.upper())
    if not cik:
        logger.debug(f"Ticker {ticker} not found in SEC CIK map")
        return {}

    try:
        url = f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json'
        r = rate_limited_get(url, headers=sec_headers(), timeout=30)

        if r.status_code != 200:
            return {}

        facts = r.json().get('facts', {}).get('us-gaap', {})

        # Map XBRL concepts to our keys (multiple concepts per metric for compatibility)
        concept_map = {
            'revenue': ['Revenues', 'RevenueFromContractWithCustomerExcludingAssessedTax', 'SalesRevenueNet'],
            'net_income': ['NetIncomeLoss'],
            'operating_income': ['OperatingIncomeLoss'],
            'eps': ['EarningsPerShareDiluted', 'EarningsPerShareBasicAndDiluted'],
            'assets': ['Assets'],
            'cash': ['CashAndCashEquivalentsAtCarryingValue'],
        }

        out = {}
        for name, concepts in concept_map.items():
            vals = []

            # Try each concept variant (companies use different XBRL tags)
            for c in concepts:
                node = facts.get(c, {})
                units = node.get('units', {})

                # Extract all values from all unit types (USD, shares, etc.)
                for unit_name, arr in units.items():
                    for x in arr:
                        # Only include official filings (not amendments unless necessary)
                        if x.get('form') in ('10-Q', '10-Q/A', '10-K', '20-F', '6-K'):
                            vals.append(x)

            # Sort by end date (most recent first), keep last 8 quarters
            vals.sort(key=lambda x: x.get('end', ''), reverse=True)
            out[name] = vals[:8]

        logger.debug(f"Fetched SEC data for {ticker}: {len(out)} metrics")
        return out

    except Exception as e:
        logger.warning(f"Failed to get SEC data for {ticker}: {e}")
        return {}


# Cached Yahoo Finance crumb & cookies for authenticated REST endpoints
_yf_crumb = None
_yf_cookies = None
_yf_crumb_time = None

YF_DEFAULT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.5',
}


def get_yahoo_crumb_and_cookies(force_refresh: bool = False):
    """
    Get or refresh Yahoo Finance crumb and cookies via requests.Session.
    Visits finance.yahoo.com options page first to obtain valid browser session cookies
    before querying getcrumb on query1.finance.yahoo.com.
    """
    global _yf_crumb, _yf_cookies, _yf_crumb_time
    now = time.time()
    if not force_refresh and _yf_crumb is not None and _yf_cookies is not None and (now - (_yf_crumb_time or 0) < 3600):
        return _yf_crumb, _yf_cookies

    headers = YF_DEFAULT_HEADERS

    try:
        s = requests.Session()
        s.headers.update(headers)
        s.get('https://finance.yahoo.com/quote/SPY/options', timeout=10)
        r_crumb = s.get('https://query1.finance.yahoo.com/v1/test/getcrumb', timeout=10)
        if r_crumb.status_code == 200 and r_crumb.text:
            _yf_crumb = r_crumb.text.strip()
            _yf_cookies = s.cookies
            _yf_crumb_time = now
            return _yf_crumb, _yf_cookies
    except Exception as e:
        logger.debug(f"Failed to acquire Yahoo Finance crumb via session: {e}")

    try:
        r_fc = requests.get('https://fc.yahoo.com', headers=headers, timeout=10)
        cookies = r_fc.cookies
        r_crumb = requests.get('https://query1.finance.yahoo.com/v1/test/getcrumb', headers=headers, cookies=cookies, timeout=10)
        if r_crumb.status_code == 200 and r_crumb.text:
            _yf_crumb = r_crumb.text.strip()
            _yf_cookies = cookies
            _yf_crumb_time = now
            return _yf_crumb, _yf_cookies
    except Exception as e:
        logger.debug(f"Failed to acquire Yahoo Finance crumb via fc: {e}")

    return None, None


def get_yahoo_financial_snapshot(ticker: str) -> Dict:
    """
    Get financial snapshot from Yahoo Finance (FREE - no API key required).

    Yahoo Finance provides real-time financial metrics via unofficial API.
    Data includes:
    - Market cap
    - Debt to equity ratio
    - Current ratio
    - Gross margins
    - Operating margins
    - Analyst recommendations

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")

    Returns:
        Dict with Yahoo Finance data (nested structure)
        Empty dict if ticker not found or on error
    """
    try:
        modules = 'financialData,defaultKeyStatistics,price,summaryDetail,calendarEvents'
        url = YF_QUOTE_SUMMARY.format(ticker=ticker)
        headers = YF_DEFAULT_HEADERS
        params = {'modules': modules}

        crumb, cookies = _yf_crumb, _yf_cookies
        if crumb:
            params['crumb'] = crumb

        r = requests.get(url, params=params, headers=headers, cookies=cookies, timeout=15)

        if r.status_code in (401, 429):
            crumb, cookies = get_yahoo_crumb_and_cookies(force_refresh=True)
            if crumb:
                params['crumb'] = crumb
                r = requests.get(url, params=params, headers=headers, cookies=cookies, timeout=15)

        if r.status_code != 200:
            return {}

        result = ((r.json().get('quoteSummary') or {}).get('result') or [{}])[0]
        logger.debug(f"Fetched Yahoo Finance data for {ticker}")
        return result

    except Exception as e:
        logger.warning(f"Failed to get Yahoo data for {ticker}: {e}")
        return {}


_market_regime_cache: Dict[str, Any] = {}
_market_regime_cache_at: float = 0.0


def compute_market_regime(benchmark_symbol: str = MARKET_BENCHMARK_SYMBOL) -> Dict[str, Any]:
    """Broad-market trend regime from the benchmark's own 50/200-day averages.

    Mirrors the trading bots' macro benchmark leg (price vs SMA20/SMA200
    alignment) on daily scales, using the same Yahoo snapshot fields the
    per-ticker scorer already fetches. Fail-open: any missing data degrades
    to NEUTRAL so a Yahoo outage can never block or tilt picking. Cached for
    MARKET_REGIME_CACHE_TTL_SECONDS — one fetch per run/hour, not per ticker.
    """
    global _market_regime_cache, _market_regime_cache_at
    now = time.time()
    if (_market_regime_cache.get("benchmark_symbol") == benchmark_symbol
            and now - _market_regime_cache_at < MARKET_REGIME_CACHE_TTL_SECONDS):
        return dict(_market_regime_cache)

    result: Dict[str, Any] = {
        "regime": "NEUTRAL",
        "benchmark_symbol": benchmark_symbol,
        "benchmark_price": None,
        "benchmark_ma50": None,
        "benchmark_ma200": None,
        "source": "unavailable",
    }
    try:
        yf = get_yahoo_financial_snapshot(benchmark_symbol)
        price = latest_numeric(yf, ['price', 'regularMarketPrice'])
        ma50 = latest_numeric(yf, ['summaryDetail', 'fiftyDayAverage'])
        ma200 = latest_numeric(yf, ['summaryDetail', 'twoHundredDayAverage'])
        if price and ma50 and ma200:
            if price > ma50 > ma200:
                result["regime"] = "BULL"
            elif price < ma50 < ma200:
                result["regime"] = "BEAR"
            result["benchmark_price"] = price
            result["benchmark_ma50"] = ma50
            result["benchmark_ma200"] = ma200
            result["source"] = "yahoo_snapshot"
    except Exception as e:
        logger.warning(f"Market regime computation failed (fail-open NEUTRAL): {e}")

    _market_regime_cache = result
    _market_regime_cache_at = now
    logger.info(
        f"🌐 Market regime: {result['regime']} ({benchmark_symbol} "
        f"price={result['benchmark_price']}, ma50={result['benchmark_ma50']}, "
        f"ma200={result['benchmark_ma200']}, source={result['source']})"
    )
    return dict(result)


def _regime_composite_tilt(fundamentals: Dict[str, Any], regime: str) -> float:
    """Composite-score multiplier for one candidate under the market regime.

    BULL: confirmed uptrend persistence earns a momentum tilt.
    BEAR: non-defensive names are penalized (defensive = levered <100%
    debt/equity in Yahoo percent units, current ratio >= 1.2, positive
    operating margin); downtrend persistence compounds the penalty.
    NEUTRAL/unknown: no tilt (1.0).
    """
    persistence = str((fundamentals or {}).get('trend_persistence') or '').lower()
    if regime == "BULL":
        return REGIME_BULL_UPTREND_TILT if persistence == "uptrend" else 1.0
    if regime == "BEAR":
        defensive = _is_defensive_quality(fundamentals)
        tilt = 1.0 if defensive else REGIME_BEAR_PENALTY
        if persistence == "downtrend":
            tilt *= REGIME_BEAR_DOWNTREND_EXTRA
        return tilt
    return 1.0



def _is_defensive_quality(fundamentals: Dict[str, Any]) -> bool:
    """Defensive balance-sheet/margin quality (shared by BEAR tilt + discovery)."""
    debt = fundamentals.get('debt_to_equity')
    current = fundamentals.get('current_ratio')
    op_margin = fundamentals.get('operating_margin')
    return (debt is not None and debt < 100
            and current is not None and current >= 1.2
            and op_margin is not None and op_margin > 0)


def discover_regime_candidates(
    market_regime: Optional[Dict[str, Any]] = None,
    top_n: int = REGIME_DISCOVERY_TOP_N,
    weight_adjustments: Optional[Dict[str, float]] = None,
) -> List[Dict]:
    """Generate NEW candidates from the market regime itself (multi-bagger hunt).

    Scans the existing SECTOR_TO_CANDIDATES growth universe and keeps names
    whose profile fits the current regime:
      BULL    — uptrend persistence + revenue growth >= 15% + profitable
      BEAR    — defensive quality (low leverage, liquid, >=10% op margin),
                still growing, not in a downtrend
      NEUTRAL — above-50MA or uptrend growers (bull-lite criteria)
    All require normalized fundamental score >= REGIME_DISCOVERY_MIN_SCORE.
    Returns rank_news-shaped dicts (news_source='regime_discovery') for the
    existing score_candidates pipeline; fail-open [] on any global error.
    """
    try:
        regime_ctx = market_regime or compute_market_regime()
        regime = str(regime_ctx.get('regime') or 'NEUTRAL').upper()

        flat = [(sector, ticker) for sector, tickers in SECTOR_TO_CANDIDATES.items()
                for ticker in tickers]

        def _evaluate(item):
            sector, ticker = item
            try:
                fund = compute_fundamental_score(ticker, weight_adjustments=weight_adjustments)
            except Exception as e:
                logger.warning(f"Regime discovery: failed to score {ticker}: {e}")
                return None
            score = float(fund.get('score', 0) or 0)
            if score < REGIME_DISCOVERY_MIN_SCORE:
                return None
            persistence = str(fund.get('trend_persistence') or 'unknown').lower()
            rev_yoy = fund.get('revenue_yoy')
            op_margin = fund.get('operating_margin')
            if regime == 'BEAR':
                if persistence == 'downtrend':
                    return None
                if not _is_defensive_quality(fund):
                    return None
                if op_margin is None or op_margin < REGIME_DISCOVERY_BEAR_MIN_OP_MARGIN:
                    return None
                if rev_yoy is None or rev_yoy <= 0:
                    return None
            else:  # BULL or NEUTRAL: growth + trend persistence
                min_persistence = ('uptrend',) if regime == 'BULL' else ('uptrend', 'above_50ma')
                if persistence not in min_persistence:
                    return None
                if rev_yoy is None or rev_yoy < REGIME_DISCOVERY_BULL_MIN_REV_YOY:
                    return None
                if op_margin is None or op_margin <= 0:
                    return None
            price = fund.get('current_price')
            ma200 = fund.get('ma_200')
            rs_ratio = (price / ma200) if price and ma200 else None
            thesis_bits = [
                f"{ticker} surfaced by regime discovery ({regime}): "
                f"fundamental score {score:.0f}, persistence={persistence}"
            ]
            if rev_yoy is not None:
                thesis_bits.append(f"revenue YoY {rev_yoy:.0%}")
            if rs_ratio is not None:
                thesis_bits.append(f"price/200DMA {rs_ratio:.2f}x (relative strength)")
            return {
                'headline': f"Regime discovery ({regime}): {ticker} growth/quality setup",
                # Map fundamental strength onto the explosiveness scale so the
                # composite (60% explosiveness + 40% fundamentals) is comparable
                # to news-driven picks; score_candidates bypasses the threshold
                # for regime_discovery items (already regime-filtered here).
                'explosiveness': round(min(score / 10.0, 10.0), 2),
                'industry': sector,
                'direct_ticker': ticker,
                'impacted_us_tickers': [ticker],
                'thesis': '; '.join(thesis_bits),
                'rationale_short': f'Regime-relative-strength discovery ({regime})',
                'news_source': 'regime_discovery',
                'published_at': datetime.now(UTC).isoformat(),
                'fundamental_score': score,
                'ticker': ticker,
            }

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(_evaluate, flat))
        candidates = [r for r in results if r]
        candidates.sort(key=lambda c: c.get('fundamental_score', 0), reverse=True)
        logger.info(
            f"🌐 Regime discovery ({regime}): {len(candidates)} of {len(flat)} "
            f"universe tickers qualified, returning top {min(top_n, len(candidates))}"
        )
        return candidates[:top_n]
    except Exception as e:
        logger.warning(f"Regime discovery failed (fail-open, no candidates): {e}")
        return []

_av_earnings_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_finnhub_earnings_cache: Dict[str, Tuple[float, Optional[float]]] = {}




def get_alpha_earnings(ticker: str) -> Dict:
    """
    Get earnings data from Alpha Vantage (OPTIONAL - requires ALPHAVANTAGE_API_KEY).
    Cached for 24 hours to prevent exceeding the 25 calls/day free tier quota.

    Alpha Vantage provides:
    - Quarterly EPS actual vs. expected
    - Earnings surprise percentage
    - Historical earnings trends

    Free tier: 25 requests/day
    Premium: $49/month

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")

    Returns:
        Dict with earnings data (empty if API key not set or on error)

    API Docs: https://www.alphavantage.co/documentation/
    """
    now = time.time()
    if ticker in _av_earnings_cache:
        cached_time, cached_data = _av_earnings_cache[ticker]
        if now - cached_time < 86400:  # 24h TTL
            return cached_data

    key = env('ALPHAVANTAGE_API_KEY')
    if not key:
        logger.debug("Alpha Vantage API key not set, skipping earnings data")
        return {}

    try:
        r = requests.get(ALPHA_VANTAGE_URL, params={
            'function': 'EARNINGS',
            'symbol': ticker,
            'apikey': key
        }, timeout=15)

        if r.status_code != 200:
            return {}

        data = r.json()
        if isinstance(data, dict) and ('Information' in data or 'Note' in data):
            logger.warning(f"Alpha Vantage rate limit reached for {ticker}: {data.get('Information') or data.get('Note')}")
            # Cache empty failure for 1 hour so we don't spam a rate-limited endpoint
            _av_earnings_cache[ticker] = (now, {})
            return {}

        logger.debug(f"Fetched Alpha Vantage earnings data for {ticker}")
        if isinstance(data, dict) and 'quarterlyEarnings' in data:
            _av_earnings_cache[ticker] = (now, data)
        return data

    except Exception as e:
        logger.warning(f"Failed to get Alpha Vantage data for {ticker}: {e}")
        return {}


def get_finnhub_earnings_surprise(ticker: str) -> Optional[float]:
    """
    Fetch quarterly EPS surprise from Finnhub (60 requests/minute free tier).
    Provides resilient fallback when Alpha Vantage is rate-limited or hits 25 calls/day limit.

    Returns:
        float: EPS surprise percentage as decimal (e.g. 0.045 for +4.5%), or None
    """
    now = time.time()
    if ticker in _finnhub_earnings_cache:
        cached_time, val = _finnhub_earnings_cache[ticker]
        if now - cached_time < 86400:
            return val

    key = env('FINNHUB_API_KEY')
    if not key:
        return None

    try:
        data = safe_get('https://finnhub.io/api/v1/stock/earnings', params={
            'symbol': ticker,
            'token': key
        }, timeout=10)
        if isinstance(data, list) and len(data) > 0:
            surprise_pct = data[0].get('surprisePercent')
            if surprise_pct not in (None, 'None'):
                val = float(surprise_pct) / 100.0
                _finnhub_earnings_cache[ticker] = (now, val)
                return val
    except Exception as e:
        logger.debug(f"Finnhub earnings surprise query failed for {ticker}: {e}")

    _finnhub_earnings_cache[ticker] = (now, None)
    return None


def latest_numeric(obj, path_list):
    """
    Extract numeric value from nested dict following path.

    Helper function to navigate Yahoo Finance's nested response structure.

    Args:
        obj: Dict to navigate
        path_list: List of keys to follow (e.g., ['price', 'marketCap'])

    Returns:
        Numeric value or None if path not found

    Example:
        >>> data = {'price': {'marketCap': {'raw': 3000000000}}}
        >>> latest_numeric(data, ['price', 'marketCap'])
        3000000000
    """
    cur = obj
    for k in path_list:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]

    # Yahoo Finance returns {'raw': value, 'fmt': formatted_string}
    if isinstance(cur, dict) and 'raw' in cur:
        cur = cur['raw']
    if isinstance(cur, (int, float)):
        return float(cur)
    return None


def safe_yoy_from_quarters(items):
    """
    Calculate Year-over-Year growth from quarterly data.

    Compares Q0 (most recent) to Q4 (same quarter last year).

    Args:
        items: List of quarterly data points (sorted newest first)
        Each item has 'val' and 'end' fields

    Returns:
        YoY growth rate as decimal (e.g., 0.15 = 15% growth)
        None if insufficient data

    Example:
        >>> quarters = [{'val': 100}, {'val': 90}, {'val': 85}, {'val': 80}, {'val': 87}]
        >>> safe_yoy_from_quarters(quarters)
        0.1494  # (100/87 - 1) = 14.94% growth
    """
    if len(items) >= 5:
        try:
            a = float(items[0]['val'])  # Most recent quarter
            b = float(items[4]['val'])  # Same quarter last year
            if b != 0:
                return (a / b) - 1.0
        except (ValueError, KeyError, TypeError):
            return None
    return None


def latest_val(items):
    """
    Get latest value from list of quarterly data points.

    Args:
        items: List of data points with 'val' field

    Returns:
        Float value or None if empty/invalid
    """
    try:
        return float(items[0]['val']) if items else None
    except (ValueError, KeyError, TypeError, IndexError):
        return None


# Cache for compute_fundamental_score within run
_fundamental_scores_cache: Dict[Any, Dict[str, Any]] = {}


def compute_fundamental_score(ticker: str, weight_adjustments: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    """
    Compute fundamental score (0-100) for a ticker.

    This is the core fundamental analysis function. It:
    1. Fetches data from SEC EDGAR (free)
    2. Fetches data from Yahoo Finance (free)
    3. Fetches earnings from Alpha Vantage (optional)
    4. Calculates composite score from multiple metrics

    Scoring Algorithm:
    - Baseline: 50 (neutral)
    - Revenue YoY: +20 to -15 (growth is very important)
    - Net income positive: +8 or -8
    - Operating income positive: +6 or -6
    - Gross margin: +8 to -5 (vs 20% baseline)
    - Operating margin: +10 to -6
    - Debt/Equity < 100: +4, > 250: -4
    - Current ratio >= 1.2: +4, else -4
    - EPS surprise: +10 to -8
    - Analyst recommendation <= 2.2: +3, >= 3.5: -3

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")

    Returns:
        Dict with:
        - score: 0-100 (clamped)
        - revenue_yoy: Revenue growth rate
        - net_income: Latest quarterly net income
        - operating_income: Latest quarterly operating income
        - cash: Latest cash balance
        - market_cap: Current market capitalization
        - debt_to_equity: Debt to equity ratio
        - current_ratio: Current assets / current liabilities
        - gross_margin: Gross profit margin
        - operating_margin: Operating profit margin
        - eps_surprise: Latest earnings surprise percentage
        - recommendation_mean: Analyst recommendation (1=buy, 5=sell)
        - fundamental_reasons: String explaining score adjustments

    Note:
        Each metric is optional - missing metrics don't affect baseline score.
        This ensures we can still score companies with incomplete data.
    """
    cache_key = (ticker.upper(), tuple(sorted((weight_adjustments or {}).items())))
    if cache_key in _fundamental_scores_cache:
        return dict(_fundamental_scores_cache[cache_key])

    # Fetch data from all sources
    sec = get_companyfacts_quarterly(ticker)
    yf = get_yahoo_financial_snapshot(ticker)
    av = get_alpha_earnings(ticker)

    # Extract metrics from SEC EDGAR data
    revenue_yoy = safe_yoy_from_quarters(sec.get('revenue', []))
    net_income = latest_val(sec.get('net_income', []))
    op_income = latest_val(sec.get('operating_income', []))
    cash = latest_val(sec.get('cash', []))

    # Extract metrics from Yahoo Finance
    market_cap = latest_numeric(yf, ['price', 'marketCap'])
    debt_to_equity = latest_numeric(yf, ['financialData', 'debtToEquity'])
    current_ratio = latest_numeric(yf, ['financialData', 'currentRatio'])
    gross_margin = latest_numeric(yf, ['financialData', 'grossMargins'])
    operating_margin = latest_numeric(yf, ['financialData', 'operatingMargins'])
    recommendation = latest_numeric(yf, ['financialData', 'recommendationMean'])

    # New fields for 8-factor model
    current_price = latest_numeric(yf, ['price', 'regularMarketPrice'])
    previous_close = latest_numeric(yf, ['price', 'regularMarketPreviousClose'])
    current_volume = latest_numeric(yf, ['price', 'regularMarketVolume'])
    average_volume = latest_numeric(yf, ['price', 'averageVolume'])
    ma_50 = latest_numeric(yf, ['summaryDetail', 'fiftyDayAverage'])
    ma_200 = latest_numeric(yf, ['summaryDetail', 'twoHundredDayAverage'])

    # Extract EPS surprise from Alpha Vantage (optional)
    q_eps = ((av.get('quarterlyEarnings') or [])[:4]) if isinstance(av, dict) else []
    eps_surprise = None
    if q_eps:
        try:
            surprise_pct = q_eps[0].get('surprisePercentage')
            if surprise_pct not in (None, 'None'):
                eps_surprise = float(surprise_pct) / 100.0
        except (ValueError, TypeError, KeyError):
            eps_surprise = None

    # Fallback 1: Finnhub earnings surprise (resilient against Alpha Vantage 25/day limit)
    if eps_surprise is None:
        eps_surprise = get_finnhub_earnings_surprise(ticker)

    # Fallback 2: Yahoo Finance earnings history if available
    if eps_surprise is None and yf:
        history = (yf.get('earningsHistory') or {}).get('history') or []
        if history and isinstance(history, list):
            try:
                latest_q = history[-1]
                surp = latest_q.get('surprisePercent')
                if isinstance(surp, dict):
                    surp = surp.get('raw')
                if surp is not None:
                    eps_surprise = float(surp)
            except Exception:
                pass

    # Calculate composite score
    score = BASELINE_FUNDAMENTAL_SCORE  # Start at 50 (neutral)
    reasons = []

    # Revenue growth (most important: +20 to -15)
    if revenue_yoy is not None:
        adjustment = max(-15, min(20, revenue_yoy * 40))
        score += adjustment
        reasons.append(f'revenue_yoy={revenue_yoy:.2%} ({adjustment:+.1f})')

    # Net income positive/negative (+8 or -8)
    if net_income is not None:
        if net_income > 0:
            score += 8
            reasons.append('net_income_positive (+8)')
        else:
            score -= 8
            reasons.append('net_income_negative (-8)')

    # Operating income positive/negative (+6 or -6)
    if op_income is not None:
        if op_income > 0:
            score += 6
            reasons.append('operating_income_positive (+6)')
        else:
            score -= 6
            reasons.append('operating_income_negative (-6)')

    # Gross margin (vs 20% baseline: +8 to -5)
    if gross_margin is not None:
        adjustment = max(-5, min(8, (gross_margin - 0.20) * 20))
        score += adjustment
        reasons.append(f'gross_margin={gross_margin:.1%} ({adjustment:+.1f})')

    # Operating margin (+10 to -6)
    if operating_margin is not None:
        adjustment = max(-6, min(10, operating_margin * 20))
        score += adjustment
        reasons.append(f'operating_margin={operating_margin:.1%} ({adjustment:+.1f})')

    # Debt to equity (<100 good, >250 bad)
    if debt_to_equity is not None:
        if debt_to_equity < 100:
            score += 4
            reasons.append('debt_to_equity<100 (+4)')
        elif debt_to_equity > 250:
            score -= 4
            reasons.append('debt_to_equity>250 (-4)')
        else:
            reasons.append(f'debt_to_equity={debt_to_equity:.0f} (0)')

    # Current ratio (>=1.2 good, <1.2 bad)
    if current_ratio is not None:
        if current_ratio >= 1.2:
            score += 4
            reasons.append(f'current_ratio={current_ratio:.2f} (+4)')
        else:
            score -= 4
            reasons.append(f'current_ratio={current_ratio:.2f} (-4)')

    # EPS surprise (+10 to -8)
    if eps_surprise is not None:
        adjustment = max(-8, min(10, eps_surprise * 25))
        score += adjustment
        reasons.append(f'eps_surprise={eps_surprise:.2%} ({adjustment:+.1f})')

    # ========================================================================
    # 8-FACTOR MODEL: Additional Scoring Factors
    # ========================================================================

    # Dynamic factor weight adaptations from Closed-Loop Feedback Engine (Phase 7)
    adj = weight_adjustments or {}
    w_rel_vol = RELATIVE_VOLUME_WEIGHT * adj.get("relative_volume", 1.0)
    w_price_1d = PRICE_CONF_1D_WEIGHT * adj.get("price_momentum_1d", 1.0)
    w_analyst = ANALYST_VIEWS_WEIGHT * adj.get("analyst_views", 1.0)
    w_growth = GROWTH_QUALITY_WEIGHT * adj.get("growth_quality", 1.0)
    w_persistence = PERSISTENCE_WEIGHT * adj.get("persistence", 1.0)
    w_insider = INSIDER_BUYS_WEIGHT * adj.get("insider_buys", 1.0)
    w_congress = CONGRESS_BUYS_WEIGHT * adj.get("congress_buys", 1.0)

    # 1. Relative Volume (base weight: 4.0)
    if current_volume and average_volume and average_volume > 0:
        rel_vol = current_volume / average_volume
        if rel_vol >= 2.0:  # 2x average = strong signal
            adjustment = w_rel_vol
        elif rel_vol >= 1.5:
            adjustment = w_rel_vol * 0.6
        elif rel_vol <= 0.5:
            adjustment = -w_rel_vol * 0.5
        else:
            adjustment = 0
        score += adjustment
        reasons.append(f'rel_vol={rel_vol:.2f}x ({adjustment:+.1f})')

    # 2. 1d Price Confirmation (base weight: 50.0) - HIGHEST WEIGHT
    if current_price and previous_close and previous_close > 0:
        price_change_pct = (current_price - previous_close) / previous_close
        # Scale: ±5% = full points
        # Formula: change_pct * 20 * weight
        adjustment = max(-w_price_1d,
                        min(w_price_1d,
                            price_change_pct * 20 * w_price_1d))
        score += adjustment
        reasons.append(f'1d_price={price_change_pct:+.1%} ({adjustment:+.1f})')

    # 3. Analyst Views (base weight: 40.0) - Scaled up from ±3
    if recommendation is not None:
        if recommendation <= 2.2:  # Strong buy/buy
            adjustment = w_analyst * 0.5  # +20
        elif recommendation >= 3.5:  # Sell/strong sell
            adjustment = -w_analyst * 0.5  # -20
        else:
            # Linear scale between 2.2 and 3.5
            adjustment = (3.5 - recommendation) / 1.3 * w_analyst * 0.5
        score += adjustment
        reasons.append(f'analyst={recommendation:.1f} ({adjustment:+.1f})')

    # 4. Growth Quality (base weight: 40.0)
    if revenue_yoy is not None and gross_margin is not None and operating_margin is not None:
        # Combine revenue growth with margin quality
        quality = (revenue_yoy * 50) + (gross_margin * 20) + (operating_margin * 30)
        adjustment = max(-w_growth * 0.5,
                        min(w_growth * 0.5, quality))
        score += adjustment
        reasons.append(f'growth_quality={quality:.1f} ({adjustment:+.1f})')

    # 5. Persistence (base weight: 15.0)
    trend_persistence = 'unknown'
    if current_price and ma_50 and ma_200:
        if current_price > ma_50 > ma_200:
            adjustment = w_persistence
            trend_persistence = 'uptrend'
            reasons.append('persistence=uptrend (+15.0)')
        elif current_price < ma_50 < ma_200:
            adjustment = -w_persistence
            trend_persistence = 'downtrend'
            reasons.append('persistence=downtrend (-15.0)')
        elif current_price > ma_50:
            adjustment = w_persistence * 0.5
            trend_persistence = 'above_50ma'
            reasons.append('persistence=above_50ma (+7.5)')
        else:
            adjustment = -w_persistence * 0.5
            trend_persistence = 'below_50ma'
            reasons.append('persistence=below_50ma (-7.5)')
        score += adjustment

    # 6. Insider Buys (base weight: 30.0) - Form 4 filings via Finnhub
    insider_data = get_finnhub_insider_trades(ticker)
    insider_score = insider_data.get('insider_score', 0)
    if INSIDER_BUYS_WEIGHT > 0:
        insider_score = insider_score * (w_insider / INSIDER_BUYS_WEIGHT)
    score += insider_score
    reasons.append(insider_data.get('reason', 'no insider data'))

    # 7. Congressional Trading (base weight: 20.0) - STOCK Act disclosures via S3
    try:
        from .alternative_data_client import compute_congressional_trading_score
        congress_data = compute_congressional_trading_score(ticker, base_weight=w_congress)
        congress_score = congress_data.get('congress_score', 0.0)
        score += congress_score
        reasons.append(congress_data.get('reason', 'no congress trades'))
    except Exception as e:
        logger.warning(f"Failed to score congressional data for {ticker}: {e}")
        congress_data = {"congress_score": 0.0, "trade_count": 0, "reason": "congress feed unverified"}
        congress_score = 0.0

    # Clamp the raw score to a sane band. Negative values are legitimate - a
    # distressed company scores BELOW the neutral baseline - so the old
    # `max(0, ...)` floor collapsed every below-baseline company onto 0.
    raw_score = score
    score = max(-500, min(500, round(score, 2)))

    # Normalize to 0-100 around the neutral baseline:
    #   - neutral / no-data company    -> 50  (equals BASELINE_FUNDAMENTAL_SCORE,
    #     which the all-APIs-failed fallback and the sentinel thresholds assume)
    #   - every factor at its best     -> 100
    #   - every factor at its worst    -> 0
    # The scale factors are the theoretical maxima of |score - baseline| for
    # each factor. (The old version divided by a constant ~335 and multiplied
    # w_rel_vol by 10, so a neutral company normalized to ~15/100 while the
    # fallback path emitted a raw 50 - inverting their relative ranking.)
    POSITIVE_DEVIATION_MAX = (
        70                # base factors: rev 20 + net 8 + op 6 + gross 8 + opm 10 + D/E 4 + CR 4 + EPS 10
        + w_rel_vol       # relative volume            (max +w)
        + w_price_1d      # 1-day price confirmation   (max +/-w)
        + w_analyst * 0.5 # analyst views              (max +/-0.5w)
        + w_growth * 0.5  # growth quality             (max +/-0.5w)
        + w_persistence   # MA persistence             (max +/-w)
        + w_insider       # insider cluster buying     (capped at +w)
        + w_congress      # congressional buying       (capped at +w, never negative)
    )
    NEGATIVE_DEVIATION_MAX = (
        56                # base factors: rev 15 + net 8 + op 6 + gross 5 + opm 6 + D/E 4 + CR 4 + EPS 8
        + w_rel_vol * 0.5
        + w_price_1d
        + w_analyst * 0.5
        + w_growth * 0.5
        + w_persistence
        + w_insider * 0.5  # insider selling is capped at -0.5w
    )

    deviation = score - BASELINE_FUNDAMENTAL_SCORE
    if deviation >= 0:
        normalized_score = BASELINE_FUNDAMENTAL_SCORE + 50.0 * (deviation / POSITIVE_DEVIATION_MAX)
    else:
        normalized_score = BASELINE_FUNDAMENTAL_SCORE + 50.0 * (deviation / NEGATIVE_DEVIATION_MAX)
    normalized_score = max(0.0, min(100.0, round(normalized_score, 2)))

    # Data Quality & Missing Source Tracking
    missing_sources = []
    degradation_warnings = []

    sec_has_data = bool(sec and (sec.get('revenue') or sec.get('net_income') or sec.get('operating_income')))
    if not sec_has_data:
        missing_sources.append("SEC EDGAR")
        degradation_warnings.append("SEC quarterly filings unavailable (YoY revenue & operating margins omitted; potential ±28 pt factor impact)")

    yf_has_data = bool(yf and (yf.get('price') or yf.get('financialData') or yf.get('summaryDetail')))
    if not yf_has_data:
        missing_sources.append("Yahoo Finance")
        degradation_warnings.append("Market price & financial snapshot unavailable (price momentum, ratios, and valuation omitted)")
    else:
        if current_price is None:
            degradation_warnings.append("Current market price unavailable from Yahoo Finance (1-day momentum ±50 pt factor omitted)")
        if gross_margin is None and operating_margin is None:
            degradation_warnings.append("Margin metrics unavailable from Yahoo Finance (growth quality factor reduced)")

    if eps_surprise is None:
        missing_sources.append("Alpha Vantage (EPS)")
        degradation_warnings.append("Earnings surprise (EPS) data unavailable (Alpha Vantage factor omitted)")

    if "SEC EDGAR" in missing_sources and "Yahoo Finance" in missing_sources:
        data_quality = "DEGRADED"
    elif missing_sources:
        data_quality = "PARTIAL"
    else:
        data_quality = "FULL"

    is_degraded = (data_quality != "FULL")
    if is_degraded:
        reasons.append(f"data_quality={data_quality} (missing: {', '.join(missing_sources)})")

    result_dict = {
        'ticker': ticker,
        'score': normalized_score,  # Use normalized score
        'raw_score': raw_score,     # Keep raw for debugging
        'current_price': current_price,  # Snapshot price (entry price for the feedback loop)
        'data_quality': data_quality,
        'is_degraded': is_degraded,
        'missing_sources': missing_sources,
        'degradation_warnings': degradation_warnings,
        'revenue_yoy': revenue_yoy,
        'net_income': net_income,
        'operating_income': op_income,
        'cash': cash,
        'market_cap': market_cap,
        'debt_to_equity': debt_to_equity,
        'current_ratio': current_ratio,
        'gross_margin': gross_margin,
        'operating_margin': operating_margin,
        'eps_surprise': eps_surprise,
        'recommendation_mean': recommendation,
        'fundamental_reasons': '; '.join(reasons) if reasons else 'baseline (no data)',
        'trend_persistence': trend_persistence,
        'ma_50': ma_50,
        'ma_200': ma_200,
        'insider_score': insider_score,
        'insider_shares_net': insider_data.get('net_transactions', 0),
        'congress_score': congress_score,
        'congress_trades_count': congress_data.get('trade_count', 0),
    }
    _fundamental_scores_cache[cache_key] = result_dict
    return result_dict


# =============================================================================
# EVIDENCE DOSSIER & XAI SYNTHESIS
# =============================================================================

def build_evidence_dossier(
    ticker: str,
    industry: str,
    catalyst: str,
    fundamentals: Dict[str, Any],
    strategy_track: str = "GROWTH",
    options_data: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Build a multi-dimensional evidence dossier for a candidate stock.

    Includes:
    - Clickable SEC filing URL
    - Financial health & solvency metrics
    - Alternative data catalysts (USAspending awards, Form 4 insider purchases, Congress trades)
    - Options yield metrics (if strategy_track == 'INCOME')
    - 3 Bull Drivers + 3 Risk Warnings (XAI synthesis)
    """
    # 1. SEC Filing URL
    sec_url = "https://www.sec.gov/edgar/searchedgar/companysearch"
    try:
        sec_map = get_sec_ticker_map()
        cik = sec_map.get(ticker.upper())
        if cik:
            sec_url = f"https://www.sec.gov/edgar/browse/?CIK={cik}"
    except Exception as e:
        logger.debug(f"Could not build SEC URL for {ticker}: {e}")

    # 2. Alternative Data (Contracts & Congress)
    alt_data = {}
    alt_data_failed = False
    try:
        from .alternative_data_client import fetch_alternative_catalysts
        # USAspending matches on recipient name, not ticker symbol - resolve the
        # registrant name from the SEC ticker map so the contract search is real.
        alt_data = fetch_alternative_catalysts(ticker, company_name=get_sec_company_name(ticker))
    except Exception as e:
        logger.debug(f"Alternative data fetch failed for {ticker}: {e}")
        alt_data_failed = True

    contracts = alt_data.get("contracts", [])
    congress_trades = alt_data.get("congress_trades", [])

    # 3. Dynamic XAI Synthesis (3 Bull Drivers, 3 Risk Warnings)
    bull_thesis = []

    if strategy_track == "INCOME" and options_data:
        my = options_data.get("monthly_yield_est")
        if my is not None:
            bull_thesis.append(f"Attractive monthly covered call premium yield of {my:.1f}% ({options_data.get('annualized_yield_est', 0):.1f}% annualized)")

    if catalyst and "No news" not in catalyst and len(bull_thesis) < 3:
        bull_thesis.append(f"Catalyst: {catalyst[:85]}")

    rev_yoy = fundamentals.get("revenue_yoy")
    if rev_yoy is not None and len(bull_thesis) < 3:
        bull_thesis.append(f"Revenue growth of {rev_yoy * 100:.1f}% YoY with strong top-line momentum")
    elif len(bull_thesis) < 3:
        bull_thesis.append("Solid fundamental baseline with stable quarterly operations")

    if contracts:
        top_contract = contracts[0]
        amt_str = f"${top_contract.get('amount', 0):,.0f}" if top_contract.get('amount') else "Federal"
        bull_thesis.append(f"Awarded {amt_str} contract from {top_contract.get('agency', 'Gov')}")
    elif congress_trades:
        bull_thesis.append(f"Recent Congressional purchase disclosure by {congress_trades[0].get('representative', 'Member of Congress')}")
    else:
        insider = fundamentals.get("insider_shares_net")
        if insider and insider > 0:
            bull_thesis.append(f"Net positive insider buying of {insider:,.0f} shares")
        else:
            bull_thesis.append(f"High sector conviction in {industry}")

    risk_warnings = []
    de = fundamentals.get("debt_to_equity")
    if de is not None and de > 150:
        risk_warnings.append(f"Elevated Debt-to-Equity ratio ({de:.0f}%) requires debt service monitoring")
    else:
        risk_warnings.append("Subject to broader macro interest rate and market beta volatility")

    cr = fundamentals.get("current_ratio")
    if cr is not None and cr < 1.1:
        risk_warnings.append(f"Current ratio is tight at {cr:.2f} (working capital constraint)")
    else:
        risk_warnings.append("Execution risk in delivering against backlog and operating guidance")

    if strategy_track == "INCOME" and options_data:
        dte = options_data.get("days_to_earnings")
        if dte is not None and dte <= 30:
            risk_warnings.append(f"Earnings scheduled in {dte} days - covered call assignment risk elevated")
        else:
            risk_warnings.append("Stock price upside capped by short call strike")
    else:
        risk_warnings.append("Fast momentum can experience sharp mean-reverting pullbacks")

    # Collect missing sources and degradation warnings from fundamentals & dossier
    dossier_missing = list(fundamentals.get("missing_sources", []))
    dossier_warnings = list(fundamentals.get("degradation_warnings", []))

    if alt_data_failed:
        dossier_missing.append("USAspending / Congress Catalysts")
        dossier_warnings.append("Alternative catalyst data feeds unavailable (public contracts and congressional filings unverified)")

    if strategy_track == "INCOME":
        from .income_screener import KNOWN_ETFS
        is_etf = ticker.upper() in KNOWN_ETFS
        if not options_data or options_data.get("monthly_yield_est") is None:
            dossier_missing.append("Options Chain Greeks")
            dossier_warnings.append("Covered call options Greeks / premium yield unverified")
        elif options_data.get("days_to_earnings") is None and not is_etf:
            dossier_missing.append("Earnings Calendar")
            dossier_warnings.append("Earnings date unavailable - binary event risk unverified")

    # Determine data quality
    data_quality = fundamentals.get("data_quality", "FULL")
    if "SEC EDGAR" in dossier_missing and "Yahoo Finance" in dossier_missing:
        data_quality = "DEGRADED"
    elif len(dossier_missing) >= 3:
        data_quality = "DEGRADED"
    elif dossier_missing:
        data_quality = "PARTIAL"

    is_degraded = (data_quality != "FULL") or bool(dossier_warnings)

    if is_degraded:
        # Prepend a clear warning to risk_warnings so that the operator and downstream sentinels know
        risk_warnings.insert(0, f"⚠️ Scoring Degraded: {', '.join(dossier_missing) if dossier_missing else 'Missing key data feeds'}")

    # Determine Solvency Rating
    cr = fundamentals.get("current_ratio")
    de = fundamentals.get("debt_to_equity")
    solvency = "Adequate"
    if cr is not None and de is not None:
        if cr >= 1.5 and de < 80:
            solvency = "Pristine"
        elif cr >= 1.2 and de < 150:
            solvency = "Robust"
        elif cr < 1.0 or de > 250:
            solvency = "Distressed"

    dossier = {
        "sec_filing_url": sec_url,
        "current_price": fundamentals.get("current_price"),
        "data_quality": data_quality,
        "is_degraded": is_degraded,
        "missing_sources": dossier_missing,
        "degradation_warnings": dossier_warnings,
        "revenue_yoy": fundamentals.get("revenue_yoy"),
        "net_income": fundamentals.get("net_income"),
        "operating_income": fundamentals.get("operating_income"),
        "gross_margin": fundamentals.get("gross_margin"),
        "operating_margin": fundamentals.get("operating_margin"),
        "debt_to_equity": fundamentals.get("debt_to_equity"),
        "current_ratio": fundamentals.get("current_ratio"),
        "solvency_rating": solvency,
        "contracts": contracts,
        "usaspending_contracts": contracts,
        "contract_count": len(contracts),
        "total_contract_value": alt_data.get("total_contract_value", 0),
        "congress_trades": congress_trades,
        "congressional_trades": congress_trades,
        "congress_buy_count": len(congress_trades),
        "insider_score": fundamentals.get("insider_score", 0.0),
        "congress_score": fundamentals.get("congress_score", 0.0),
        "bull_thesis": bull_thesis[:3],
        "bull_drivers": bull_thesis[:3],
        "risk_warnings": risk_warnings[:3],
    }

    if options_data:
        clean_opt = {k: v for k, v in options_data.items() if k != "evidence_dossier"}
        dossier["options_yield_metrics"] = clean_opt
        dossier.update({
            "monthly_yield_est": clean_opt.get("monthly_yield_est"),
            "annualized_yield_est": clean_opt.get("annualized_yield_est"),
            "strike": clean_opt.get("strike"),
            "open_interest": clean_opt.get("open_interest"),
            "days_to_earnings": clean_opt.get("days_to_earnings"),
            "earnings_risk_flag": clean_opt.get("earnings_risk_flag", False),
        })

    return dossier


# =============================================================================
# PICK SELECTION (Composite Scoring)
# =============================================================================

def score_candidates(
    ranked_news: List[Dict],
    weight_adjustments: Optional[Dict[str, float]] = None,
    market_regime: Optional[Dict[str, Any]] = None
) -> List[Dict]:
    """
    Score candidate tickers and select top picks with Evidence Dossiers.
    Optionally incorporates dynamic weight adjustments from the Factor IC ledger.

    Market regime (SPY 50/200-day trend; computed once per call when not
    injected, fail-open NEUTRAL) conditions selection the way the trading
    bots' macro regime gates entry quality: BEAR raises the explosiveness
    bar and penalizes non-defensive names; BULL tilts confirmed uptrends up.
    Every pick is stamped with regime + applied tilt for feedback attribution.
    """
    regime_ctx = market_regime or compute_market_regime()
    regime_label = str(regime_ctx.get('regime') or 'NEUTRAL').upper()
    effective_threshold = EXPLOSIVENESS_THRESHOLD + (
        REGIME_BEAR_THRESHOLD_BUMP if regime_label == 'BEAR' else 0.0)
    logger.info(
        f"🌐 Scoring under market regime {regime_label} "
        f"(explosiveness threshold {effective_threshold:.1f})"
    )
    picks = []

    for news_item in ranked_news:
        # Check if this is fundamentals-only mode
        is_fundamentals_only = news_item.get('news_source') in ('fundamentals_only', 'regime_discovery')

        # Only consider highly explosive news unless in fundamentals-only mode.
        # BEAR markets demand a stronger catalyst (threshold bump above).
        explosiveness = float(news_item.get('explosiveness', 0))
        if not is_fundamentals_only and explosiveness < effective_threshold:
            continue  # Skip low-impact news (but allow fundamentals-only picks through)

        industry = news_item.get('industry', '')
        candidates = list(news_item.get('impacted_us_tickers', []))

        # Include direct ticker if present
        direct = (news_item.get('direct_ticker') or '').strip().upper()
        if direct and direct not in candidates:
            candidates = [direct] + candidates

        if not candidates:
            logger.warning(f"No candidates for industry {industry}, skipping")
            continue

        # Score each candidate ticker in this industry
        best_ticker = None
        best_score = -1
        best_fundamentals = {}
        best_regime_adjustment = 1.0

        for ticker in candidates:
            if not ticker:
                continue

            try:
                # Get fundamental analysis for this ticker (with dynamic weights if present)
                fundamentals = compute_fundamental_score(ticker, weight_adjustments=weight_adjustments)
                fundamental_score = fundamentals.get('score', BASELINE_FUNDAMENTAL_SCORE)

                # Calculate composite score: 60% explosiveness + 40% fundamentals,
                # tilted by market regime (BULL uptrend boost / BEAR penalties).
                regime_tilt = _regime_composite_tilt(fundamentals, regime_label)
                composite_score = ((explosiveness * (EXPLOSIVENESS_WEIGHT * 10)) +
                                   (fundamental_score * FUNDAMENTAL_WEIGHT)) * regime_tilt

                logger.debug(
                    f"{ticker}: explosive={explosiveness:.1f}, "
                    f"fund={fundamental_score:.0f}, "
                    f"regime={regime_label} tilt={regime_tilt:.2f}, "
                    f"composite={composite_score:.1f}"
                )

                # Track best ticker for this industry
                if composite_score > best_score:
                    best_score = composite_score
                    best_ticker = ticker
                    best_fundamentals = fundamentals
                    best_regime_adjustment = regime_tilt

            except Exception as e:
                logger.warning(f"Failed to score {ticker}: {e}")
                continue

        # Fallback: if all scorings failed, use first candidate with baseline
        if best_ticker is None and candidates:
            best_ticker = candidates[0]
            best_regime_adjustment = _regime_composite_tilt({}, regime_label)
            best_score = ((explosiveness * (EXPLOSIVENESS_WEIGHT * 10)) +
                          (BASELINE_FUNDAMENTAL_SCORE * FUNDAMENTAL_WEIGHT)) * best_regime_adjustment
            best_fundamentals = {
                'ticker': best_ticker,
                'score': BASELINE_FUNDAMENTAL_SCORE,
                'fundamental_reasons': 'No data - baseline score (all APIs failed)'
            }
            logger.warning(f"Using fallback scoring for {best_ticker}")

        # Add the best pick for this industry
        if best_ticker:
            catalyst_text = news_item.get('headline', '')
            dossier = build_evidence_dossier(
                ticker=best_ticker,
                industry=industry,
                catalyst=catalyst_text,
                fundamentals=best_fundamentals,
                strategy_track="GROWTH"
            )

            is_degraded = dossier.get('is_degraded', False)
            missing_sources = dossier.get('missing_sources', [])
            degradation_warnings = dossier.get('degradation_warnings', [])
            data_quality = dossier.get('data_quality', 'FULL')

            rat_base = f"{news_item.get('rationale_short', '')} | {news_item.get('thesis', '')}"
            if is_degraded and missing_sources:
                rat_base += f" | [⚠️ Degraded: missing {', '.join(missing_sources)}]"

            pick = {
                'industry': industry,
                'ticker': best_ticker,
                'catalyst': catalyst_text,
                'explosiveness': explosiveness,
                'fundamental_score': best_fundamentals.get('score'),
                'composite_score': round(best_score, 2),
                # Market-regime context at pick time (feedback attribution:
                # excess returns are bucketed by this in feedback_engine).
                'market_regime': regime_label,
                'regime_benchmark': {
                    'symbol': regime_ctx.get('benchmark_symbol'),
                    'price': regime_ctx.get('benchmark_price'),
                    'ma_50': regime_ctx.get('benchmark_ma50'),
                    'ma_200': regime_ctx.get('benchmark_ma200'),
                    'source': regime_ctx.get('source'),
                },
                'regime_adjustment': round(float(best_regime_adjustment), 3),
                'trend_persistence': best_fundamentals.get('trend_persistence'),
                # Snapshot price: archive_pick_snapshot() reads this as
                # entry_price, which the feedback loop needs to compute
                # forward returns for growth picks.
                'current_price': best_fundamentals.get('current_price'),
                'strategy_track': 'GROWTH',
                'candidate_source': news_item.get('news_source', 'news'),
                'status': 'PENDING_REVIEW',
                'evidence_dossier': dossier,
                'data_quality': data_quality,
                'is_degraded': is_degraded,
                'missing_sources': missing_sources,
                'degradation_warnings': degradation_warnings,

                # Financial metrics (may be None if data unavailable)
                'revenue_yoy': best_fundamentals.get('revenue_yoy'),
                'net_income': best_fundamentals.get('net_income'),
                'operating_income': best_fundamentals.get('operating_income'),
                'gross_margin': best_fundamentals.get('gross_margin'),
                'operating_margin': best_fundamentals.get('operating_margin'),
                'debt_to_equity': best_fundamentals.get('debt_to_equity'),
                'current_ratio': best_fundamentals.get('current_ratio'),
                'eps_surprise': best_fundamentals.get('eps_surprise'),
                'recommendation_mean': best_fundamentals.get('recommendation_mean'),

                # Rationale combining news and fundamentals
                'fundamental_reasons': best_fundamentals.get('fundamental_reasons', ''),
                'rationale': rat_base
            }
            picks.append(pick)

    # Sort by composite score (highest first)
    picks.sort(key=lambda x: x['composite_score'], reverse=True)

    logger.info(
        f"Generated {len(picks)} candidate picks "
        f"(filtered from {len(ranked_news)} news items)"
    )

    return picks
