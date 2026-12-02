"""Scope hardening for the In-Flight Thesis Sentinel (issue #214).

Covers three operator-reported gaps:
1. Disabled bots in bots.json must not be audited.
2. Tier-2 advisories must not be delivered for a flat bot; Tier-1 posture still is.
3. StockPicker-only symbols must be resolvable to a bot client_id when possible,
   and explicitly reported as unmapped when not.
"""

import json
from unittest.mock import MagicMock, patch

from stockpicker.sentinel import (
    _hydrate_active_positions,
    _info_has_open_position,
    _is_valid_sentinel_score,
    _load_position_snapshot,
    audit_in_flight_positions,
)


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


def test_hydrate_skips_explicitly_disabled_config_bots(tmp_path):
    path = _config_bots(tmp_path, [
        {
            "name": "live_sma", "symbol": "LIVE", "client_id": 1, "enabled": True,
            "strategy_track": "TOTAL_RETURN", "initial_score": 80.0,
        },
        {
            "name": "off_sma", "symbol": "OFF", "client_id": 2, "enabled": False,
            "strategy_track": "TOTAL_RETURN", "initial_score": 80.0,
        },
        {
            "name": "legacy_sma", "symbol": "LEGACY", "client_id": 3,
            "strategy_track": "TOTAL_RETURN", "initial_score": 80.0,
        },
    ])
    with patch("stockpicker.sentinel._find_bots_config", return_value=str(path)):
        positions = _hydrate_active_positions(None)

    symbols = [p["symbol"] for p in positions]
    assert symbols == ["LIVE", "LEGACY"]


def test_info_has_open_position_matches_flatness_gate():
    assert _info_has_open_position({"symbol": "X", "bucket1": {"entryPrice": None}}) is False
    assert _info_has_open_position({"symbol": "X", "shares": 5}) is True
    assert _info_has_open_position({
        "symbol": "X", "bucket1": {"entryPrice": 25.0, "quantity": 0},
    }) is True
    assert _info_has_open_position({
        "symbol": "X", "bucket1": {"optionSold": True},
    }) is True
    assert _info_has_open_position({
        "symbol": "X", "bucket1": {"optionState": "UNRECOVERABLE"},
    }) is True


def test_hydrate_resolves_client_id_and_position_from_overview(tmp_path):
    db = MagicMock()
    overview = MagicMock()
    overview.exists = True
    overview.to_dict.return_value = {
        "data": {
            "bot8": {
                "symbol": "AFRM",
                "bucket1": {"entryPrice": 25.0, "quantity": 4},
            }
        }
    }
    picks = MagicMock()
    picks.exists = True
    picks.to_dict.return_value = {
        "already_accepted": [
            {"symbol": "AFRM", "initial_score": 80.0, "strategy_track": "TOTAL_RETURN"},
            {"symbol": "UNMAPPED", "initial_score": 80.0},
        ]
    }
    db.collection.side_effect = lambda name: {
        "bot_overview": MagicMock(document=lambda _: MagicMock(get=lambda: overview)),
        "stock_picks": MagicMock(document=lambda _: MagicMock(get=lambda: picks)),
    }[name]

    with patch("stockpicker.sentinel._find_bots_config", return_value=None):
        positions = _hydrate_active_positions(db)

    by_symbol = {p["symbol"]: p for p in positions}
    assert by_symbol["AFRM"]["client_id"] == 8
    assert by_symbol["AFRM"]["has_open_position"] is True
    assert by_symbol["AFRM"]["position_source"] == "bot_overview/current"
    assert by_symbol["UNMAPPED"]["client_id"] is None
    assert by_symbol["UNMAPPED"]["has_open_position"] is False


def _flat_or_open_position(has_open):
    return [{
        "symbol": "KTOS", "client_id": 5, "bot_id": "ktos_sma",
        "strategy_track": "TOTAL_RETURN", "entry_score": 80.0,
        "has_open_position": has_open, "position_source": "bot_overview/current",
    }]


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_tier2_suppressed_for_flat_but_mirrored(mock_score, mock_hydrate):
    mock_hydrate.return_value = _flat_or_open_position(False)
    mock_score.return_value = _full(40.0)
    db = MagicMock()

    with patch("stockpicker.firestore_utils.run_stock_pick_rmw") as mock_rmw, \
            patch("stockpicker.sentinel._persist_bot_telemetry") as mock_bot_write:
        summary = audit_in_flight_positions(db=db, force=True)

    assert summary["actions_summary"]["THESIS_INVALIDATION_EXIT"] == 1
    assert summary["suppressed_advisories"] == [{
        "symbol": "KTOS",
        "action": "THESIS_INVALIDATION_EXIT",
        "reason": "no open position in bot_overview/current at audit time",
    }]
    telemetry = summary["results"][0]["thesis_telemetry"]
    assert telemetry["has_open_position"] is False
    assert telemetry["suppressed_advisory"] == "THESIS_INVALIDATION_EXIT"
    # No bot document write means no status mirror and no operator notification.
    mock_bot_write.assert_not_called()
    mock_rmw.assert_called_once()


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_tier2_delivered_for_open_position(mock_score, mock_hydrate):
    mock_hydrate.return_value = _flat_or_open_position(True)
    mock_score.return_value = _full(40.0)
    db = MagicMock()

    with patch("stockpicker.sentinel._persist_bot_telemetry") as mock_bot_write:
        summary = audit_in_flight_positions(db=db, force=True)

    assert summary["suppressed_advisories"] == []
    assert summary["results"][0]["thesis_telemetry"]["has_open_position"] is True
    written = mock_bot_write.call_args.args[1]
    assert written["thesis_telemetry"]["action_instruction"] == "THESIS_INVALIDATION_EXIT"


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_tier1_posture_still_delivered_while_flat(mock_score, mock_hydrate):
    mock_hydrate.return_value = _flat_or_open_position(False)
    mock_score.return_value = _full(70.0)
    db = MagicMock()

    with patch("stockpicker.sentinel._persist_bot_telemetry") as mock_bot_write:
        summary = audit_in_flight_positions(db=db, force=True)

    assert summary["actions_summary"]["TIGHTEN_STOPS"] == 1
    assert summary["suppressed_advisories"] == []
    written = mock_bot_write.call_args.args[1]
    assert written["thesis_telemetry"]["action_instruction"] == "TIGHTEN_STOPS"


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_unmapped_symbol_is_reported_and_not_written_to_bot(mock_score, mock_hydrate):
    mock_hydrate.return_value = [{
        "symbol": "UNMAPPED", "client_id": None, "entry_score": 80.0,
        "strategy_track": "TOTAL_RETURN", "has_open_position": True,
    }]
    mock_score.return_value = _full(82.0)
    bots_collection = MagicMock()
    db = MagicMock()
    db.collection.side_effect = lambda name: bots_collection if name == "bots" else MagicMock()

    with patch("stockpicker.firestore_utils.run_stock_pick_rmw") as mock_rmw:
        summary = audit_in_flight_positions(db=db, force=True)

    assert summary["unmapped"][0]["symbol"] == "UNMAPPED"
    assert summary["positions_checked"] == 1
    bots_collection.document.assert_not_called()
    mock_rmw.assert_called_once()


def test_malformed_position_values_are_ignored():
    assert _is_valid_sentinel_score("not-a-number") is False
    assert _info_has_open_position({
        "shares": "bad",
        "quantity": "bad",
        "bucket1": {"entryPrice": "bad", "optionContracts": "bad"},
    }) is False


def test_snapshot_with_non_dict_data_is_ignored():
    db = MagicMock()
    doc = MagicMock()
    doc.to_dict.return_value = {"data": "not-a-dict"}
    db.collection("bot_overview").document("current").get.return_value = doc
    assert _load_position_snapshot(db) == ({}, {})


def test_hydrate_ignores_malformed_registry_entries(tmp_path):
    path = _config_bots(tmp_path, ["bad-entry", {"symbol": "", "client_id": 1}])
    db = MagicMock()
    picks = MagicMock()
    picks.exists = True
    picks.to_dict.return_value = {
        "already_accepted": ["bad-entry", {"symbol": ""}, {
            "symbol": "OK", "initial_score": 80.0,
        }]
    }
    db.collection.side_effect = lambda name: {
        "stock_picks": MagicMock(document=lambda _: MagicMock(get=lambda: picks)),
    }.get(name, MagicMock())

    with patch("stockpicker.sentinel._find_bots_config", return_value=str(path)):
        positions = _hydrate_active_positions(db)

    assert [p["symbol"] for p in positions] == ["OK"]


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_non_numeric_entry_score_degrades(mock_score, mock_hydrate):
    mock_hydrate.return_value = [{
        "symbol": "KTOS", "client_id": 5, "entry_score": "bad", "has_open_position": True,
    }]
    db = MagicMock()

    summary = audit_in_flight_positions(db=db, force=True)

    assert summary["positions_checked"] == 0
    assert "not numeric" in summary["degraded"][0]["reason"]


@patch("stockpicker.sentinel._hydrate_active_positions")
@patch("stockpicker.core.compute_fundamental_score")
def test_mirror_ignores_non_dict_accepted_items(mock_score, mock_hydrate):
    mock_hydrate.return_value = _flat_or_open_position(True)
    mock_score.return_value = _full(82.0)
    db = MagicMock()

    def _fake_rmw(doc_ref, mutate_fn, db):
        mutate_fn({"already_accepted": ["bad-entry", {"symbol": "ktos"}]})
        return True

    with patch("stockpicker.firestore_utils.run_stock_pick_rmw", side_effect=_fake_rmw):
        summary = audit_in_flight_positions(db=db, force=True)

    assert summary["positions_checked"] == 1


def test_info_has_open_position_ignores_cleared_bucket_with_stale_quantity():
    assert _info_has_open_position({
        "symbol": "NVDA",
        "bucket2": {
            "entryPrice": None,
            "quantity": 207,
            "unrealizedPnL": -249.52,
            "optionSold": False,
        },
    }) is False
    assert _info_has_open_position({
        "symbol": "NVDA",
        "bucket2": {
            "entryPrice": None,
            "quantity": 207,
            "optionSold": True,
        },
    }) is True
