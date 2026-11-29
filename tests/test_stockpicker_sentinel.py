"""
Unit tests for In-Flight Thesis Sentinel & Downstream Adaptive Gateway (Phase 6).

Verifies:
1. Mid-trade thesis evaluation and score delta calculation (ΔS = S_today - S_entry)
2. Tier 1 Mild Decay (ΔS in [-25, -10] or S_today < 60) triggering TIGHTEN_STOPS (recommended_stop_tightening = 0.5)
3. Tier 2 Severe Drop (S_today < 50 or ΔS <= -30) triggering THESIS_INVALIDATION_EXIT
4. Track 2 Covered Call Volatility Expansion (ATR > 3.5%) triggering VOLATILITY_LOCKOUT
5. Track 2 Covered Call Impending Earnings (<= 10 days) triggering EARLY_CALL_HARVEST
6. Telemetry persistence to Firestore (bots/bot_{client_id} and stock_picks/current)
7. Feature flag disabled-by-default behavior and dynamic runtime toggling
"""

import json

import pytest
from unittest.mock import MagicMock, patch, mock_open

from stockpicker.sentinel import audit_in_flight_positions, is_sentinel_enabled, set_sentinel_enabled


def _full(score, **extra):
    """A scorer payload with every expected source available."""
    payload = {
        "score": score,
        "data_quality": "FULL",
        "is_degraded": False,
        "missing_sources": [],
    }
    payload.update(extra)
    return payload


def _full_cc(**extra):
    """An income-screener payload with real options/earnings data."""
    payload = {
        "data_quality": "FULL",
        "is_degraded": False,
        "missing_sources": [],
        "used_synthetic_options": False,
    }
    payload.update(extra)
    return payload


def test_sentinel_disabled_by_default():
    """Verify that Sentinel is switched off by default and returns disabled status without work."""
    set_sentinel_enabled(False)
    assert is_sentinel_enabled() is False

    summary = audit_in_flight_positions(db=None)
    assert summary["status"] == "disabled"
    assert summary["enabled"] is False
    assert summary["positions_checked"] == 0
    assert "switched off" in summary["message"]


def test_sentinel_toggle_state():
    """Verify that Sentinel can be toggled on and off at runtime."""
    set_sentinel_enabled(True)
    assert is_sentinel_enabled() is True

    set_sentinel_enabled(False)
    assert is_sentinel_enabled() is False


@pytest.fixture(autouse=True)
def enable_sentinel_for_functional_tests(request):
    """Enable Sentinel for functional algorithmic tests, unless specifically testing disabled."""
    if "disabled" not in request.node.name:
        set_sentinel_enabled(True)
        yield
        set_sentinel_enabled(False)
    else:
        yield


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_sentinel_score_50_threshold_invalidates(mock_score, mock_hydrate):
    """F5: S_today < 50 invalidates regardless of delta (documented threshold)."""
    mock_hydrate.return_value = [{
        "symbol": "KTOS",
        "client_id": 5,
        "bot_id": "ktos_sma",
        "strategy_track": "GROWTH",
        "entry_score": 55.0
    }]
    # Only -6 ΔS, but 49 is below the 50 invalidation line.
    mock_score.return_value = _full(49.0)

    summary = audit_in_flight_positions(db=None)

    assert summary["actions_summary"]["THESIS_INVALIDATION_EXIT"] == 1
    assert summary["results"][0]["thesis_telemetry"]["thesis_state"] == "INVALIDATED"


@patch("stockpicker.sentinel._hydrate_active_positions")
def test_sentinel_skips_position_without_entry_score(mock_hydrate):
    """F4: no entry score -> skipped & flagged, never scored against a fake 75.0."""
    mock_hydrate.return_value = [{
        "symbol": "KTOS",
        "client_id": 5,
        "bot_id": "ktos_sma",
        "strategy_track": "GROWTH",
        "entry_score": None
    }]

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 0
    assert len(summary["degraded"]) == 1
    assert summary["degraded"][0]["symbol"] == "KTOS"
    assert summary["results"] == []


def test_sentinel_hydrate_uses_real_track_and_score(tmp_path):
    """F3/F4 regression: strategy_track & initial_score come from the registry.

    Exercises the REAL hydration path (bots.json) rather than patching
    _hydrate_active_positions, so the INCOME track actually engages Track 2.
    """
    cfg = {
        "bots": [{
            "name": "jnj_sma",
            "symbol": "JNJ",
            "client_id": 8,
            "strategy_track": "INCOME",
            "initial_score": 78.0,
        }]
    }

    with patch("stockpicker.sentinel._find_bots_config", return_value=str(tmp_path / "bots.json")), \
         patch("os.path.exists", return_value=True), \
         patch("builtins.open", mock_open(read_data=json.dumps(cfg))), \
         patch("stockpicker.core.compute_fundamental_score", return_value=_full(78.0)), \
         patch("stockpicker.income_screener.evaluate_covered_call_candidate",
               return_value=_full_cc(days_to_earnings=45, est_atr_pct=4.2)):
        summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 1
    assert summary["degraded"] == []
    assert summary["actions_summary"]["VOLATILITY_LOCKOUT"] == 1
    res = summary["results"][0]
    assert res["strategy_track"] == "INCOME"
    assert res["thesis_telemetry"]["entry_score"] == 78.0


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_sentinel_healthy_position(mock_score, mock_hydrate):
    """Test position with stable or improving score remains HEALTHY with HOLD action."""
    mock_hydrate.return_value = [{
        "symbol": "KTOS",
        "client_id": 5,
        "bot_id": "ktos_sma",
        "strategy_track": "GROWTH",
        "entry_score": 80.0
    }]
    # Score improved slightly to 82.0
    mock_score.return_value = _full(82.0)

    summary = audit_in_flight_positions(db=None)

    assert summary["status"] == "success"
    assert summary["positions_checked"] == 1
    assert summary["actions_summary"]["HOLD"] == 1

    res = summary["results"][0]
    assert res["symbol"] == "KTOS"
    assert res["thesis_telemetry"]["thesis_state"] == "HEALTHY"
    assert res["thesis_telemetry"]["action_instruction"] == "HOLD"
    assert res["thesis_telemetry"]["score_delta"] == 2.0


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_sentinel_mild_decay_tighten_stops(mock_score, mock_hydrate):
    """Test Tier 1 Mild Decay (ΔS in [-10, -25]) triggers TIGHTEN_STOPS."""
    mock_hydrate.return_value = [{
        "symbol": "CRWD",
        "client_id": 6,
        "bot_id": "crwd_sma",
        "strategy_track": "GROWTH",
        "entry_score": 85.0
    }]
    # Score dropped by 18 points (85 -> 67)
    mock_score.return_value = _full(67.0)

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 1
    assert summary["actions_summary"]["TIGHTEN_STOPS"] == 1

    res = summary["results"][0]
    assert res["thesis_telemetry"]["thesis_state"] == "MILD_DECAY"
    assert res["thesis_telemetry"]["action_instruction"] == "TIGHTEN_STOPS"
    assert res["thesis_telemetry"]["recommended_stop_tightening"] == 0.5
    assert res["thesis_telemetry"]["score_delta"] == -18.0


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_sentinel_severe_drop_thesis_invalidation(mock_score, mock_hydrate):
    """Test Tier 2 Severe Drop (ΔS <= -30) triggers THESIS_INVALIDATION_EXIT."""
    mock_hydrate.return_value = [{
        "symbol": "NVDA",
        "client_id": 7,
        "bot_id": "nvda_sma",
        "strategy_track": "GROWTH",
        "entry_score": 90.0
    }]
    # Score dropped by 36 points (90 -> 54)
    mock_score.return_value = _full(54.0)

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 1
    assert summary["actions_summary"]["THESIS_INVALIDATION_EXIT"] == 1

    res = summary["results"][0]
    assert res["thesis_telemetry"]["thesis_state"] == "INVALIDATED"
    assert res["thesis_telemetry"]["action_instruction"] == "THESIS_INVALIDATION_EXIT"
    assert any("collapsed" in flag for flag in res["thesis_telemetry"]["invalidation_flags"])


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.income_screener.evaluate_covered_call_candidate")
@patch("stockpicker.core.compute_fundamental_score")
def test_sentinel_track2_earnings_collision(mock_score, mock_cc, mock_hydrate):
    """Test Track 2 impending earnings (<=10 days) triggers EARLY_CALL_HARVEST."""
    mock_hydrate.return_value = [{
        "symbol": "JNJ",
        "client_id": 8,
        "bot_id": "jnj_sma",
        "strategy_track": "INCOME",
        "entry_score": 78.0
    }]
    mock_score.return_value = _full(77.0)
    # Earnings report in 5 days!
    mock_cc.return_value = _full_cc(days_to_earnings=5, est_atr_pct=1.2)

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 1
    assert summary["actions_summary"]["EARLY_CALL_HARVEST"] == 1

    res = summary["results"][0]
    assert res["thesis_telemetry"]["thesis_state"] == "EARNINGS_HAZARD"
    assert res["thesis_telemetry"]["action_instruction"] == "EARLY_CALL_HARVEST"
    assert any("earnings" in flag.lower() for flag in res["thesis_telemetry"]["invalidation_flags"])


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.income_screener.evaluate_covered_call_candidate")
@patch("stockpicker.core.compute_fundamental_score")
def test_sentinel_track2_volatility_lockout(mock_score, mock_cc, mock_hydrate):
    """Test Track 2 ATR expansion (>3.5%) triggers VOLATILITY_LOCKOUT."""
    mock_hydrate.return_value = [{
        "symbol": "XLF",
        "client_id": 9,
        "bot_id": "xlf_sma",
        "strategy_track": "INCOME",
        "entry_score": 75.0
    }]
    mock_score.return_value = _full(75.0)
    # ATR spiked to 4.2% (> 3.5% ceiling)
    mock_cc.return_value = _full_cc(days_to_earnings=45, est_atr_pct=4.2)

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 1
    assert summary["actions_summary"]["VOLATILITY_LOCKOUT"] == 1

    res = summary["results"][0]
    assert res["thesis_telemetry"]["thesis_state"] == "VOLATILITY_EXPANSION"
    assert res["thesis_telemetry"]["action_instruction"] == "VOLATILITY_LOCKOUT"


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_sentinel_persists_to_firestore(mock_score, mock_hydrate):
    """Test telemetry writes to bots/{bot_doc_id} and updates stock_picks/current."""
    mock_hydrate.return_value = [{
        "symbol": "KTOS",
        "client_id": 5,
        "bot_id": "ktos_sma",
        "strategy_track": "GROWTH",
        "entry_score": 85.0
    }]
    mock_score.return_value = _full(85.0)

    mock_db = MagicMock()
    mock_bot_doc = MagicMock()
    mock_current_doc = MagicMock()
    mock_current_doc.exists = True
    mock_current_doc.to_dict.return_value = {
        "already_accepted": [{"symbol": "KTOS", "current_score": 85.0}]
    }

    def mock_collection(name):
        col = MagicMock()
        if name == "bots":
            col.document.return_value = mock_bot_doc
        elif name == "stock_picks":
            col.document.return_value.get.return_value = mock_current_doc
        return col

    mock_db.collection.side_effect = mock_collection

    summary = audit_in_flight_positions(db=mock_db)

    assert summary["status"] == "success"
    # Verify writes to bots/bot_5: telemetry plus the entry-score snapshot feed.
    assert mock_bot_doc.set.call_count == 2
    saved_bot_payload = next(
        args[0] for args, _ in mock_bot_doc.set.call_args_list
        if "thesis_telemetry" in args[0]
    )
    assert saved_bot_payload["client_id"] == 5
    assert saved_bot_payload["symbol"] == "KTOS"
    assert "thesis_telemetry" in saved_bot_payload
    snapshot_payload = next(
        args[0] for args, _ in mock_bot_doc.set.call_args_list
        if "sentinel_score_snapshot" in args[0]
    )
    assert snapshot_payload["sentinel_score_snapshot"]["score"] == 85.0


@patch("stockpicker.sentinel._hydrate_active_positions")
def test_sentinel_degrades_out_of_range_entry_score(mock_hydrate):
    """Bug #8: thresholds are only meaningful on the baseline-50 0-100 scale."""
    mock_hydrate.return_value = [{
        "symbol": "BADENTRY",
        "client_id": 9,
        "strategy_track": "TOTAL_RETURN",
        "entry_score": 175.0,
    }]

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 0
    assert summary["degraded"][0]["symbol"] == "BADENTRY"
    assert "0-100 invariant" in summary["degraded"][0]["reason"]
    assert summary["results"] == []


@patch("stockpicker.core.compute_fundamental_score")
@patch("stockpicker.sentinel._hydrate_active_positions")
def test_sentinel_degrades_out_of_range_fresh_score(mock_hydrate, mock_score):
    """Bug #8: NaN/Inf/out-of-range scores must never reach the 50/60 tiers."""
    mock_hydrate.return_value = [{
        "symbol": "BADFRESH",
        "client_id": 10,
        "strategy_track": "TOTAL_RETURN",
        "entry_score": 70.0,
    }]
    mock_score.return_value = _full(float("nan"))

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 0
    assert summary["degraded"][0]["symbol"] == "BADFRESH"
    assert "0-100 invariant" in summary["degraded"][0]["reason"]
    assert summary["results"] == []


@patch("stockpicker.core.compute_fundamental_score")
@patch("stockpicker.sentinel._hydrate_active_positions")
def test_sentinel_defaults_to_canonical_total_return_track(mock_hydrate, mock_score):
    """GROWTH is not a canonical mode; an unstamped bot defaults to TOTAL_RETURN."""
    mock_hydrate.return_value = [{
        "symbol": "NOTRACK",
        "client_id": 11,
        "entry_score": 70.0,
    }]
    mock_score.return_value = _full(70.0)

    summary = audit_in_flight_positions(db=None)

    assert summary["results"][0]["strategy_track"] == "TOTAL_RETURN"


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.income_screener.evaluate_covered_call_candidate")
@patch("stockpicker.core.compute_fundamental_score")
def test_track2_degrades_synthetic_options(mock_score, mock_cc, mock_hydrate):
    """A synthetic option chain must not drive a lockout or harvest advisory."""
    mock_hydrate.return_value = [{
        "symbol": "JNJ", "client_id": 8, "strategy_track": "INCOME",
        "entry_score": 78.0, "has_open_position": True,
    }]
    mock_score.return_value = _full(78.0)
    mock_cc.return_value = {
        "days_to_earnings": 5,
        "est_atr_pct": 4.2,
        "data_quality": "DEGRADED",
        "is_degraded": True,
        "missing_sources": ["Options chain"],
        "used_synthetic_options": True,
    }

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 0
    assert summary["results"] == []
    assert summary["actions_summary"]["VOLATILITY_LOCKOUT"] == 0
    assert summary["actions_summary"]["EARLY_CALL_HARVEST"] == 0
    assert summary["degraded"][0]["track"] == "income"
    assert summary["degraded"][0]["missing_sources"] == ["Options chain"]


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.income_screener.evaluate_covered_call_candidate")
@patch("stockpicker.core.compute_fundamental_score")
def test_track2_ignores_past_earnings_date(mock_score, mock_cc, mock_hydrate):
    """A cached earnings date that has already passed is not a collision."""
    mock_hydrate.return_value = [{
        "symbol": "JNJ", "client_id": 8, "strategy_track": "INCOME",
        "entry_score": 78.0, "has_open_position": True,
    }]
    mock_score.return_value = _full(78.0)
    mock_cc.return_value = _full_cc(days_to_earnings=-3, est_atr_pct=1.2)

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 1
    assert summary["actions_summary"]["EARLY_CALL_HARVEST"] == 0
    assert summary["results"][0]["thesis_telemetry"]["action_instruction"] == "HOLD"


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.income_screener.evaluate_covered_call_candidate")
@patch("stockpicker.core.compute_fundamental_score")
def test_track2_non_numeric_atr_does_not_lockout(mock_score, mock_cc, mock_hydrate):
    mock_hydrate.return_value = [{
        "symbol": "JNJ", "client_id": 8, "strategy_track": "INCOME",
        "entry_score": 78.0, "has_open_position": True,
    }]
    mock_score.return_value = _full(78.0)
    mock_cc.return_value = _full_cc(days_to_earnings=45, est_atr_pct="bad")

    summary = audit_in_flight_positions(db=None)

    assert summary["positions_checked"] == 1
    assert summary["actions_summary"]["VOLATILITY_LOCKOUT"] == 0
