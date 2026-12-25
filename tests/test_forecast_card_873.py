"""#873: MarketForecastAgent situation card (Agent Efficiency board).

Service-side pinning: fleet forecast status aggregates from bot_overview
``forecast_*`` fields (mirrors the ML/MC aggregation), and the per-day
situation aggregates ``opportunity_candidates`` by ET calendar day —
coverage is the week-1 plumbing check of the pre-registered shadow test.
"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from services.agent_efficiency_service import AgentEfficiencyService
from tests.test_agent_efficiency_service import _FakeDb

ET = ZoneInfo("America/New_York")


def _cand(symbol, generated_at, forecast=None):
    doc = {"symbol": symbol, "generated_at": generated_at, "features": {}}
    if forecast is not None:
        doc["features"]["market_forecast"] = forecast
    return doc


def test_forecast_daily_summary_et_day_and_coverage():
    docs = [
        _cand("NVDA", "2026-12-24T15:00:00+00:00",
              {"p_up": 0.6, "expected_r": 0.2, "uncertainty": 0.8}),
        # 2026-12-25T02:00Z is still 2026-12-24 evening in ET.
        _cand("NVDA", "2026-12-25T02:00:00+00:00"),
        _cand("IWM", "2026-12-25T15:00:00+00:00",
              {"p_up": 0.4, "expected_r": -0.1, "uncertainty": 0.96}),
        _cand("MSFT", "not-a-timestamp", {"p_up": 0.9}),
        {"symbol": "CAT"},  # no generated_at: ignored, never guessed
    ]
    day24 = AgentEfficiencyService._forecast_daily_summary(docs, date(2026, 12, 24))
    assert day24["total"] == 2
    assert day24["with_forecast"] == 1
    assert day24["coverage_pct"] == 50.0
    assert day24["mean_p_up"] == 0.6
    assert day24["by_symbol"]["NVDA"]["total"] == 2
    assert day24["by_symbol"]["NVDA"]["with_forecast"] == 1

    day25 = AgentEfficiencyService._forecast_daily_summary(docs, date(2026, 12, 25))
    assert day25["total"] == 1
    assert day25["with_forecast"] == 1
    assert day25["mean_p_up"] == 0.4
    assert day25["mean_expected_r"] == -0.1


def test_forecast_daily_summary_empty_day():
    summary = AgentEfficiencyService._forecast_daily_summary([], date(2026, 12, 25))
    assert summary["total"] == 0
    assert summary["coverage_pct"] is None
    assert summary["mean_p_up"] is None
    assert summary["by_symbol"] == {}


def _overview_docs():
    return [
        {
            "symbol": "NVDA", "regime_status": "BULL",
            "strategy_intent": "TREND_MOMENTUM_GROWTH",
            "forecast_mode": "shadow",
            "forecast_model_version": "mf-v1-cde0f4ef",
            "forecast_model_status": "unapproved",
            "forecast_model_approved": False,
            "forecast_candidates_scored": 12,
            "forecast_last_p_up": 0.55,
        },
        {
            "symbol": "MSFT", "regime_status": "NEUTRAL",
            "strategy_intent": "NEUTRAL_RANGE_HARVEST",
            "forecast_mode": "shadow",
            "forecast_model_version": "mf-v1-cde0f4ef",
            "forecast_model_status": "unapproved",
            "forecast_model_approved": False,
            "forecast_candidates_scored": 3,
        },
    ]


def test_forecast_card_aggregation_and_daily_today():
    today_et = datetime.now(ET).date()
    now_iso = datetime.now(timezone.utc).isoformat()
    candidates = [
        _cand("NVDA", now_iso, {"p_up": 0.6, "expected_r": 0.2, "uncertainty": 0.8}),
        _cand("NVDA", now_iso),
        _cand("MSFT", now_iso, {"p_up": 0.5, "expected_r": 0.0, "uncertainty": 1.0}),
    ]
    service = AgentEfficiencyService(db=_FakeDb({
        "bot_overview": _overview_docs(),
        "opportunity_candidates": candidates,
    }))
    summary = service.get_summary()
    card = summary["agent_scores"]["MarketForecastAgent"]
    m = card["metrics"]
    assert card["status"] == "PAUSED"  # shadow + unapproved: known, not degraded
    assert card["headline_metric_value"] == "shadow"
    assert m["forecast_mode"] == "shadow"
    assert m["forecast_model_status"] == "unapproved"
    assert m["forecast_model_approved"] is False
    assert m["forecast_model_version"] == "mf-v1-cde0f4ef"
    assert m["forecast_candidates_scored"] == 15
    assert m["forecast_bots_reporting"] == 2
    assert m["forecast_daily_date"] == today_et.isoformat()
    assert m["forecast_daily_total"] == 3
    assert m["forecast_daily_with_forecast"] == 2
    assert m["forecast_daily_coverage_pct"] == 66.7
    assert m["forecast_daily_mean_p_up"] == 0.55
    assert summary["agent_count"] == 9
    assert summary["fleet_health"] == "HEALTHY"


def test_forecast_card_explicit_date_falls_back_without_where():
    """Explicit ?date= must not crash on collections without where()
    support (the range query fails open to the fetched population)."""
    today_et = datetime.now(ET).date().isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()
    service = AgentEfficiencyService(db=_FakeDb({
        "bot_overview": _overview_docs(),
        "opportunity_candidates": [_cand("NVDA", now_iso, {"p_up": 0.7})],
    }))
    summary = service.get_summary(date_str=today_et)
    m = summary["agent_scores"]["MarketForecastAgent"]["metrics"]
    assert m["forecast_daily_date"] == today_et
    assert m["forecast_daily_total"] == 1
    assert m["forecast_daily_coverage_pct"] == 100.0


def test_forecast_card_absent_is_paused_not_reporting():
    service = AgentEfficiencyService(db=_FakeDb({
        "bot_overview": [{"symbol": "NVDA", "regime_status": "BULL",
                          "strategy_intent": "TREND_MOMENTUM_GROWTH"}],
    }))
    card = service.get_summary()["agent_scores"]["MarketForecastAgent"]
    assert card["status"] == "PAUSED"
    assert card["headline_metric_value"] == "Not reporting"
    assert card["metrics"]["forecast_bots_reporting"] == 0
    assert card["metrics"]["forecast_daily_coverage_pct"] is None


def test_forecast_card_invalid_date_defaults_to_today():
    service = AgentEfficiencyService(db=_FakeDb({"bot_overview": _overview_docs()}))
    summary = service.get_summary(date_str="not-a-date")
    m = summary["agent_scores"]["MarketForecastAgent"]["metrics"]
    assert m["forecast_daily_date"] == datetime.now(ET).date().isoformat()
