"""Profile dynamic_capital_utilization surfacing in bot-params (#594 follow-up).

Utilization is profile-level config in tradingbot-bots (0.95 in both
profiles); bot-params serves per-bot JSON. load_bot_parameters injects the
bot's profile utilization into params.capital so the UI can label dynamic
fleet sizing truthfully. Bot-level overrides always win.
"""

import json
from pathlib import Path
from unittest.mock import patch

import main


def _write_profile(tmp_path, name="paper", util=0.95):
    profiles = tmp_path / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / f"{name}.json").write_text(
        json.dumps({"capital": {"dynamic_capital_utilization": util}})
    )
    return profiles


def test_injects_profile_utilization_when_absent(tmp_path, monkeypatch):
    profiles = _write_profile(tmp_path)
    monkeypatch.setattr(main, "_profile_search_dirs", lambda: [str(profiles)])
    monkeypatch.setattr(main, "_profile_name_for_symbol", lambda sym: "paper")

    params = {"capital": {"capital_per_bucket_long": 25000.0}}
    out = main._inject_profile_utilization(params, "nvda")
    assert out["capital"]["dynamic_capital_utilization"] == 0.95
    # Input never mutated
    assert "dynamic_capital_utilization" not in params["capital"]


def test_bot_level_utilization_wins(tmp_path, monkeypatch):
    profiles = _write_profile(tmp_path, util=0.95)
    monkeypatch.setattr(main, "_profile_search_dirs", lambda: [str(profiles)])
    monkeypatch.setattr(main, "_profile_name_for_symbol", lambda sym: "paper")

    params = {"capital": {"dynamic_capital_utilization": 0.5}}
    out = main._inject_profile_utilization(params, "nvda")
    assert out["capital"]["dynamic_capital_utilization"] == 0.5


def test_no_profile_or_missing_file_leaves_params_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "_profile_search_dirs", lambda: [str(tmp_path / "nope")])
    monkeypatch.setattr(main, "_profile_name_for_symbol", lambda sym: "paper")
    params = {"capital": {"capital_per_bucket_long": 25000.0}}
    assert main._inject_profile_utilization(params, "nvda") == params

    monkeypatch.setattr(main, "_profile_name_for_symbol", lambda sym: None)
    assert main._inject_profile_utilization(params, "nvda") == params


def test_canonical_profiles_carry_utilization():
    # Canonical profiles live in tradingbot-bots/config/profiles; resolve
    # via the same search dirs runtime uses (sibling, then the
    # build-injected bundled copy in CI/Cloud Run).
    roots = [Path(d) for d in main._profile_search_dirs()]
    for name in ("paper", "live"):
        path = next((r / f"{name}.json" for r in roots if (r / f"{name}.json").exists()), None)
        assert path is not None, f"{name} profile not found in {roots}"
        data = json.loads(path.read_text())
        assert data["capital"]["dynamic_capital_utilization"] == 0.95


def test_load_bot_parameters_injects_profile_utilization(monkeypatch, tmp_path):
    """End-to-end: real sibling NVDA params gain capital.dynamic_capital_utilization."""
    profiles = _write_profile(tmp_path, util=0.95)
    monkeypatch.setattr(main, "_profile_search_dirs", lambda: [str(profiles)])
    monkeypatch.setattr(main, "_profile_name_for_symbol", lambda sym: "paper")
    # Avoid cross-test cache hits carrying uninjected params.
    with main._bot_params_cache["lock"]:
        main._bot_params_cache["params"].pop("nvda", None)
        main._bot_params_cache["mtimes"].pop("nvda", None)
    # If the sibling bots-repo checkout is absent (Cloud Run image), the
    # bundled mirror serves the same file — either path must inject.
    params = main.load_bot_parameters("NVDA")
    if params is None:
        return  # environment without bot configs; helper tests above cover logic
    assert params["capital"]["dynamic_capital_utilization"] == 0.95
