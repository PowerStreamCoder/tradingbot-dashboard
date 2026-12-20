"""Market-regime conditioning for the stock picker (2026-12-20).

Covers:
- compute_market_regime: BULL/BEAR/NEUTRAL from SPY 50/200-day averages,
  fail-open NEUTRAL when the snapshot is unavailable, hourly cache.
- _regime_composite_tilt: BULL uptrend boost, BEAR defensive waiver,
  BEAR non-defensive + downtrend compounding penalties.
- score_candidates: BEAR explosiveness threshold bump, composite tilt,
  regime stamps on picks.
- feedback archive: regime fields persisted on the pick snapshot.
"""

from unittest.mock import patch

import pytest

from stockpicker import core
from stockpicker.core import (
    EXPLOSIVENESS_THRESHOLD,
    _regime_composite_tilt,
    compute_market_regime,
    score_candidates,
)


@pytest.fixture(autouse=True)
def _reset_regime_cache():
    core._market_regime_cache = {}
    core._market_regime_cache_at = 0.0
    yield
    core._market_regime_cache = {}
    core._market_regime_cache_at = 0.0


def _spy_snapshot(price, ma50, ma200):
    return {
        "price": {"regularMarketPrice": price},
        "summaryDetail": {"fiftyDayAverage": ma50, "twoHundredDayAverage": ma200},
    }


@pytest.mark.parametrize("price,ma50,ma200,expected", [
    (110.0, 105.0, 100.0, "BULL"),
    (95.0, 100.0, 105.0, "BEAR"),
    (102.0, 105.0, 100.0, "NEUTRAL"),
    (108.0, 100.0, 105.0, "NEUTRAL"),
])
def test_compute_market_regime_labels(price, ma50, ma200, expected):
    with patch.object(core, "get_yahoo_financial_snapshot",
                      return_value=_spy_snapshot(price, ma50, ma200)):
        result = compute_market_regime()
    assert result["regime"] == expected
    assert result["source"] == "yahoo_snapshot"


def test_compute_market_regime_fail_open():
    with patch.object(core, "get_yahoo_financial_snapshot", return_value={}):
        result = compute_market_regime()
    assert result["regime"] == "NEUTRAL"
    assert result["source"] == "unavailable"


def test_compute_market_regime_cached():
    calls = {"n": 0}

    def fake_snapshot(sym):
        calls["n"] += 1
        return _spy_snapshot(110.0, 105.0, 100.0)

    with patch.object(core, "get_yahoo_financial_snapshot", side_effect=fake_snapshot):
        assert compute_market_regime()["regime"] == "BULL"
        assert compute_market_regime()["regime"] == "BULL"
    assert calls["n"] == 1


DEFENSIVE = {"debt_to_equity": 80.0, "current_ratio": 1.5, "operating_margin": 0.12}


def test_regime_tilt_bull_uptrend_only():
    assert _regime_composite_tilt({"trend_persistence": "uptrend"}, "BULL") == 1.10
    assert _regime_composite_tilt({"trend_persistence": "above_50ma"}, "BULL") == 1.0
    assert _regime_composite_tilt({}, "BULL") == 1.0


def test_regime_tilt_bear_defensive_waived():
    fund = {**DEFENSIVE, "trend_persistence": "above_50ma"}
    assert _regime_composite_tilt(fund, "BEAR") == 1.0


def test_regime_tilt_bear_non_defensive_and_downtrend():
    fund = {"debt_to_equity": 250.0, "current_ratio": 0.9,
            "operating_margin": 0.05, "trend_persistence": "above_50ma"}
    assert _regime_composite_tilt(fund, "BEAR") == pytest.approx(0.85)
    fund["trend_persistence"] = "downtrend"
    assert _regime_composite_tilt(fund, "BEAR") == pytest.approx(0.765)


def test_regime_tilt_neutral_is_identity():
    assert _regime_composite_tilt({"trend_persistence": "downtrend"}, "NEUTRAL") == 1.0
    assert _regime_composite_tilt({}, "NEUTRAL") == 1.0


def _news_item(explosiveness):
    return {
        "explosiveness": explosiveness,
        "industry": "Technology",
        "impacted_us_tickers": ["TEST"],
        "direct_ticker": "TEST",
        "headline": "Big catalyst",
        "rationale_short": "r",
        "thesis": "t",
    }


def _fake_fundamentals(**overrides):
    fund = {
        "score": 70.0,
        "current_price": 100.0,
        "trend_persistence": "uptrend",
        "revenue_yoy": 0.2,
        "debt_to_equity": 300.0,
        "current_ratio": 0.9,
        "operating_margin": 0.05,
    }
    fund.update(overrides)
    return fund


def _run_score(regime_label, explosiveness=8.0, **fund_overrides):
    regime_ctx = {"regime": regime_label, "benchmark_symbol": "SPY",
                  "benchmark_price": 100.0, "benchmark_ma50": 95.0,
                  "benchmark_ma200": 90.0, "source": "test"}
    with patch.object(core, "compute_fundamental_score",
                      return_value=_fake_fundamentals(**fund_overrides)), \
         patch.object(core, "build_evidence_dossier",
                      return_value={"is_degraded": False, "missing_sources": [],
                                    "degradation_warnings": [], "data_quality": "FULL"}):
        return score_candidates([_news_item(explosiveness)], market_regime=regime_ctx)


def test_score_candidates_bear_threshold_bump_blocks_marginal_news():
    # 8.0 clears the base 7.5 bar but not the BEAR 8.5 bar.
    assert EXPLOSIVENESS_THRESHOLD == 7.5
    assert _run_score("BEAR", explosiveness=8.0) == []
    picks = _run_score("NEUTRAL", explosiveness=8.0)
    assert len(picks) == 1
    assert picks[0]["market_regime"] == "NEUTRAL"
    assert picks[0]["regime_adjustment"] == 1.0


def test_score_candidates_bull_uptrend_tilt_and_stamps():
    picks = _run_score("BULL", explosiveness=9.0)
    assert len(picks) == 1
    pick = picks[0]
    assert pick["market_regime"] == "BULL"
    assert pick["regime_adjustment"] == 1.1
    assert pick["trend_persistence"] == "uptrend"
    assert pick["regime_benchmark"]["symbol"] == "SPY"
    expected = (9.0 * 6.0 + 70.0 * 0.4) * 1.10
    assert pick["composite_score"] == pytest.approx(expected, abs=0.01)


def test_score_candidates_bear_non_defensive_penalty():
    picks = _run_score("BEAR", explosiveness=9.0)
    assert len(picks) == 1
    assert picks[0]["regime_adjustment"] == pytest.approx(0.85)


def test_archive_snapshot_carries_regime_fields():
    from stockpicker.feedback_engine import archive_pick_snapshot

    written = {}

    class _FakeDoc:
        exists = False

        def to_dict(self):
            return None

        def set(self, data, merge=False):
            written.update(data)

    class _FakeCollection:
        def document(self, _id):
            return _FakeDoc()

    class _FakeDB:
        def collection(self, _name):
            return _FakeCollection()

    candidate = {
        "ticker": "TEST",
        "composite_score": 80.0,
        "fundamental_score": 70.0,
        "explosiveness": 9.0,
        "current_price": 100.0,
        "market_regime": "BEAR",
        "regime_benchmark": {"symbol": "SPY", "price": 95.0},
        "regime_adjustment": 0.85,
        "trend_persistence": "downtrend",
    }
    pick_id = archive_pick_snapshot(_FakeDB(), candidate, "2026-12-20")
    assert pick_id == "2026-12-20_TEST"
    assert written["market_regime"] == "BEAR"
    assert written["regime_adjustment"] == 0.85
    assert written["trend_persistence"] == "downtrend"


# ---------------------------------------------------------------------------
# Regime discovery track
# ---------------------------------------------------------------------------
from stockpicker.core import discover_regime_candidates  # noqa: E402


def _disc_fund(**overrides):
    fund = {
        "score": 75.0,
        "trend_persistence": "uptrend",
        "revenue_yoy": 0.30,
        "operating_margin": 0.15,
        "debt_to_equity": 300.0,
        "current_ratio": 0.9,
        "current_price": 120.0,
        "ma_200": 100.0,
    }
    fund.update(overrides)
    return fund


def _run_discovery(regime, funds_by_ticker):
    universe = {"Growth": list(funds_by_ticker.keys())}

    def fake_score(ticker, weight_adjustments=None):
        return funds_by_ticker[ticker]

    ctx = {"regime": regime, "benchmark_symbol": "SPY"}
    with patch.object(core, "SECTOR_TO_CANDIDATES", universe), \
         patch.object(core, "compute_fundamental_score", side_effect=fake_score):
        return discover_regime_candidates(market_regime=ctx, top_n=5)


def test_discovery_bull_selects_uptrend_growers_only():
    funds = {
        "WINR": _disc_fund(),
        "DOWN": _disc_fund(trend_persistence="downtrend"),
        "SLOW": _disc_fund(revenue_yoy=0.05),
        "WEAK": _disc_fund(score=40.0),
        "LOSS": _disc_fund(operating_margin=-0.05),
    }
    out = _run_discovery("BULL", funds)
    assert [c["ticker"] for c in out] == ["WINR"]
    assert out[0]["news_source"] == "regime_discovery"
    assert out[0]["explosiveness"] == pytest.approx(7.5)
    assert "1.20x" in out[0]["thesis"]  # RS ratio 120/100 stamped in thesis


def test_discovery_bear_selects_defensive_growers_only():
    funds = {
        "SAFE": _disc_fund(trend_persistence="above_50ma", debt_to_equity=80.0,
                           current_ratio=1.5, operating_margin=0.20, revenue_yoy=0.10),
        "LEV": _disc_fund(trend_persistence="above_50ma", debt_to_equity=300.0,
                          current_ratio=1.5, operating_margin=0.20),
        "DOWN": _disc_fund(trend_persistence="downtrend", debt_to_equity=80.0,
                           current_ratio=1.5, operating_margin=0.20),
    }
    out = _run_discovery("BEAR", funds)
    assert [c["ticker"] for c in out] == ["SAFE"]


def test_discovery_neutral_accepts_above_50ma_growers():
    funds = {
        "MID": _disc_fund(trend_persistence="above_50ma"),
        "LOW": _disc_fund(trend_persistence="below_50ma"),
    }
    out = _run_discovery("NEUTRAL", funds)
    assert [c["ticker"] for c in out] == ["MID"]


def test_discovery_fail_open_on_scoring_errors():
    def boom(ticker, weight_adjustments=None):
        raise RuntimeError("api down")

    ctx = {"regime": "BULL", "benchmark_symbol": "SPY"}
    with patch.object(core, "SECTOR_TO_CANDIDATES", {"Growth": ["AAA"]}), \
         patch.object(core, "compute_fundamental_score", side_effect=boom):
        assert discover_regime_candidates(market_regime=ctx) == []


def test_discovery_pick_bypasses_bear_threshold_in_scoring():
    # Discovery item explosiveness 7.5 (score 75) would fail the BEAR 8.5 bar
    # as news, but regime_discovery items bypass the threshold (pre-filtered).
    funds = {"WINR": _disc_fund(trend_persistence="above_50ma", debt_to_equity=80.0,
                                current_ratio=1.5, operating_margin=0.20, revenue_yoy=0.10)}
    discovery = _run_discovery("BEAR", funds)
    assert len(discovery) == 1
    regime_ctx = {"regime": "BEAR", "benchmark_symbol": "SPY",
                  "benchmark_price": 95.0, "benchmark_ma50": 100.0,
                  "benchmark_ma200": 105.0, "source": "test"}
    with patch.object(core, "compute_fundamental_score",
                      return_value=_fake_fundamentals(
                          trend_persistence="above_50ma", debt_to_equity=80.0,
                          current_ratio=1.5, operating_margin=0.20)), \
         patch.object(core, "build_evidence_dossier",
                      return_value={"is_degraded": False, "missing_sources": [],
                                    "degradation_warnings": [], "data_quality": "FULL"}):
        picks = score_candidates(discovery, market_regime=regime_ctx)
    assert len(picks) == 1
    assert picks[0]["candidate_source"] == "regime_discovery"
    assert picks[0]["market_regime"] == "BEAR"
