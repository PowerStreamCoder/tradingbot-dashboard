"""Entry-score baseline capture for the In-Flight Thesis Sentinel (#214).

The dashboard publishes its own score to `bots/bot_{client_id}` on every audit;
the bot freezes that value as `initial_score` when a position opens. This file
covers the dashboard half of that contract: hydrate the captured baseline and
publish a fresh, formula-consistent snapshot.
"""

import json
from unittest.mock import MagicMock, patch

from stockpicker.sentinel import _hydrate_active_positions, audit_in_flight_positions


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
def _config_bots(tmp_path, bots):
    path = tmp_path / "bots.json"
    path.write_text(json.dumps({"bots": bots}))
    return path


def _bots_db(docs_by_id):
    """Minimal Firestore stand-in that records writes to bots/bot_{id}."""
    db = MagicMock()
    docs = {key: dict(value) for key, value in docs_by_id.items()}
    refs = {}

    def _make_ref(doc_id):
        ref = MagicMock()
        ref.get.return_value = MagicMock(
            to_dict=lambda: dict(docs.get(doc_id) or {})
        )

        def set(payload, merge=False):
            docs.setdefault(doc_id, {}).update(payload)

        ref.set.side_effect = set
        return ref

    coll = MagicMock()
    coll._docs = docs
    coll.document.side_effect = lambda doc_id: refs.setdefault(
        doc_id, _make_ref(doc_id))
    db.collection.side_effect = (
        lambda name: coll if name == "bots" else MagicMock()
    )

    def _doc(doc_id):
        return coll.document(doc_id)

    return db, coll, _doc


def test_hydrate_reads_bot_captured_initial_score(tmp_path):
    path = _config_bots(tmp_path, [{
        "name": "live_sma", "symbol": "NVDA", "client_id": 4, "enabled": True,
        "strategy_track": "TOTAL_RETURN", "initial_score": None,
    }])
    db, _, _ = _bots_db({"bot_4": {
        "initial_score": 61.25,
        "initial_score_source": "dashboard_stockpicker",
        "initial_score_quality_full": True,
    }})

    with patch("stockpicker.sentinel._find_bots_config", return_value=str(path)):
        positions = _hydrate_active_positions(db)

    assert positions[0]["entry_score"] == 61.25


def test_hydrate_rejects_captured_score_without_dashboard_source(tmp_path):
    path = _config_bots(tmp_path, [{
        "name": "live_sma", "symbol": "NVDA", "client_id": 4, "enabled": True,
        "strategy_track": "TOTAL_RETURN",
    }])
    db, _, _ = _bots_db({"bot_4": {"initial_score": 61.25}})

    with patch("stockpicker.sentinel._find_bots_config", return_value=str(path)):
        positions = _hydrate_active_positions(db)

    assert positions[0]["entry_score"] is None


def test_hydrate_rejects_out_of_range_captured_score(tmp_path):
    path = _config_bots(tmp_path, [{
        "name": "live_sma", "symbol": "NVDA", "client_id": 4, "enabled": True,
        "strategy_track": "TOTAL_RETURN",
    }])
    db, _, _ = _bots_db({"bot_4": {
        "initial_score": 140.0,
        "initial_score_source": "dashboard_stockpicker",
    }})

    with patch("stockpicker.sentinel._find_bots_config", return_value=str(path)):
        positions = _hydrate_active_positions(db)

    assert positions[0]["entry_score"] is None


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_audit_publishes_fresh_snapshot_for_scored_symbol(mock_score, mock_hydrate):
    mock_hydrate.return_value = [{
        "symbol": "NVDA", "client_id": 4, "entry_score": 70.0,
        "strategy_track": "TOTAL_RETURN", "has_open_position": True,
    }]
    mock_score.return_value = _full(68.5)
    db, coll, doc = _bots_db({})

    summary = audit_in_flight_positions(db=db, force=True)

    assert summary["positions_checked"] == 1
    snap = coll._docs["bot_4"]["sentinel_score_snapshot"]
    assert snap["score"] == 68.5
    assert snap["symbol"] == "NVDA"
    assert snap["source"] == "dashboard_stockpicker"
    assert snap["quality_full"] is True
    assert snap["data_quality"] == "FULL"
    assert snap["missing_sources"] == []
    assert snap["evaluated_at"]
    assert doc("bot_4").set.call_args.kwargs["merge"] is True


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_audit_publishes_snapshot_for_degraded_symbol(mock_score, mock_hydrate):
    mock_hydrate.return_value = [{
        "symbol": "MSFT", "client_id": 5, "entry_score": None,
        "strategy_track": "TOTAL_RETURN", "has_open_position": True,
    }]
    mock_score.return_value = _full(55.0)
    db, coll, _ = _bots_db({})

    summary = audit_in_flight_positions(db=db, force=True)

    assert summary["positions_checked"] == 0
    assert summary["degraded"][0]["symbol"] == "MSFT"
    assert coll._docs["bot_5"]["sentinel_score_snapshot"]["score"] == 55.0


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_audit_rejects_out_of_spec_snapshot(mock_score, mock_hydrate):
    mock_hydrate.return_value = [{
        "symbol": "MSFT", "client_id": 5, "entry_score": None,
        "strategy_track": "TOTAL_RETURN", "has_open_position": True,
    }]
    mock_score.return_value = _full(155.0)
    db, coll, _ = _bots_db({})

    audit_in_flight_positions(db=db, force=True)

    assert "bot_5" not in coll._docs


def test_hydrate_rejects_captured_score_without_full_quality_proof(tmp_path):
    """A baseline written before/around a feed outage has no quality proof."""
    path = _config_bots(tmp_path, [{
        "name": "live_sma", "symbol": "NVDA", "client_id": 4, "enabled": True,
        "strategy_track": "TOTAL_RETURN",
    }])
    db, _, _ = _bots_db({"bot_4": {
        "initial_score": 61.25,
        "initial_score_source": "dashboard_stockpicker",
    }})

    with patch("stockpicker.sentinel._find_bots_config", return_value=str(path)):
        positions = _hydrate_active_positions(db)

    assert positions[0]["entry_score"] is None
    assert positions[0]["entry_score_quality_rejected"] is True


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_audit_degrades_partial_score_without_action_or_snapshot(mock_score, mock_hydrate):
    """A baseline-50 score from missing feeds must look like an outage, not decay."""
    mock_hydrate.return_value = [{
        "symbol": "NVDA", "client_id": 4, "entry_score": 80.0,
        "strategy_track": "TOTAL_RETURN", "has_open_position": True,
    }]
    mock_score.return_value = {
        "score": 50.0,
        "data_quality": "PARTIAL",
        "is_degraded": True,
        "missing_sources": ["Alpha Vantage (EPS)"],
    }
    db, coll, _ = _bots_db({})

    summary = audit_in_flight_positions(db=db, force=True)

    assert summary["positions_checked"] == 0
    assert summary["results"] == []
    assert summary["actions_summary"]["TIGHTEN_STOPS"] == 0
    assert summary["actions_summary"]["THESIS_INVALIDATION_EXIT"] == 0
    degraded = summary["degraded"][0]
    assert degraded["symbol"] == "NVDA"
    assert degraded["data_quality"] == "PARTIAL"
    assert degraded["missing_sources"] == ["Alpha Vantage (EPS)"]
    assert "bot_4" not in coll._docs


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_etf_accepts_full_quality_with_structural_sec_exclusion(mock_score, mock_hydrate):
    """ETFs file no 10-Q; SEC EDGAR is inapplicable, not an outage."""
    mock_hydrate.return_value = [{
        "symbol": "IWM", "client_id": 3, "entry_score": 70.0,
        "strategy_track": "INCOME", "has_open_position": True,
    }]
    mock_score.return_value = {
        "score": 68.0,
        "data_quality": "PARTIAL",
        "is_degraded": True,
        "missing_sources": ["SEC EDGAR"],
    }
    db, coll, _ = _bots_db({})

    with patch("stockpicker.income_screener.evaluate_covered_call_candidate",
               return_value=_full_cc(days_to_earnings=45, est_atr_pct=1.2)):
        summary = audit_in_flight_positions(db=db, force=True)

    assert summary["positions_checked"] == 1
    assert summary["degraded"] == []
    snap = coll._docs["bot_3"]["sentinel_score_snapshot"]
    assert snap["quality_full"] is True
    assert snap["excluded_structural_sources"] == ["SEC EDGAR"]


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_etf_rejects_genuine_missing_source(mock_score, mock_hydrate):
    """The ETF carve-out must not excuse a real feed outage."""
    mock_hydrate.return_value = [{
        "symbol": "QQQ", "client_id": 7, "entry_score": 70.0,
        "strategy_track": "TOTAL_RETURN", "has_open_position": True,
    }]
    mock_score.return_value = {
        "score": 50.0,
        "data_quality": "DEGRADED",
        "is_degraded": True,
        "missing_sources": ["SEC EDGAR", "Yahoo Finance"],
    }
    db, coll, _ = _bots_db({})

    summary = audit_in_flight_positions(db=db, force=True)

    assert summary["positions_checked"] == 0
    assert summary["degraded"][0]["missing_sources"] == ["Yahoo Finance"]
    assert "bot_7" not in coll._docs


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_audit_names_rejected_baseline_quality(mock_score, mock_hydrate):
    mock_hydrate.return_value = [{
        "symbol": "NVDA", "client_id": 4, "entry_score": None,
        "entry_score_quality_rejected": True,
        "strategy_track": "TOTAL_RETURN", "has_open_position": True,
    }]
    mock_score.return_value = _full(68.5)

    summary = audit_in_flight_positions(db=None, force=True)

    assert "FULL-quality proof" in summary["degraded"][0]["reason"]
    assert summary["positions_checked"] == 0


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_snapshot_write_failure_never_aborts_the_audit(mock_score, mock_hydrate):
    mock_hydrate.return_value = [{
        "symbol": "NVDA", "client_id": 4, "entry_score": 70.0,
        "strategy_track": "TOTAL_RETURN", "has_open_position": True,
    }]
    mock_score.return_value = _full(68.5)
    db, coll, doc = _bots_db({})
    doc("bot_4").set.side_effect = RuntimeError("firestore down")

    summary = audit_in_flight_positions(db=db, force=True)

    assert summary["positions_checked"] == 1
    assert summary["results"][0]["thesis_telemetry"]["action_instruction"] == "HOLD"
