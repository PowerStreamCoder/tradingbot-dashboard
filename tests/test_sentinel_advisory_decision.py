"""Tier-2 sentinel advisory decision API (review item 1).

Contract: only an authenticated browser operator may record a verdict. The
endpoint transitions `bot_status/{symbol}.thesis_advisory`, appends an
immutable decision record, and returns the *ordinary* close-position command
for an accepted verdict. It never queues an order and never uses a fleet path.
"""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import main


EVAL = "2026-11-28T12:30:00+00:00"


def _advisory(action="THESIS_INVALIDATION_EXIT", status="PENDING_OPERATOR_REVIEW"):
    return {
        "symbol": "NVDA",
        "action": action,
        "status": status,
        "auto_executed": False,
        "last_evaluated": EVAL,
        "published_at": "2026-11-28T12:30:05+00:00",
        "client_id": 4,
        "positions": [
            {"bucket_group": "upward", "bucket_id": 2, "side": "long"},
            {"bucket_group": "downward", "bucket_id": 1, "side": "short"},
        ],
        "flags": ["score decay"],
    }


class FakeDoc:
    def __init__(self, data=None, exists=True):
        self._data = dict(data or {})
        self.exists = exists

    def to_dict(self):
        return dict(self._data)

    def get(self):
        return self

    def update(self, payload):
        for key, value in payload.items():
            if "." in key:
                parts = key.split(".")
                target = self._data
                for part in parts[:-1]:
                    target = target.setdefault(part, {})
                target[parts[-1]] = value
            else:
                self._data[key] = value

    def set(self, payload, merge=False):
        self._data = dict(payload) if not merge else {**self._data, **payload}
        self.exists = True


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or {}

    def document(self, key):
        return self.docs.setdefault(key, FakeDoc(exists=False))

    def get(self):
        return [doc for doc in self.docs.values() if doc.exists]


class ExplodingDB:
    def __init__(self, collection_name):
        self.collection_name = collection_name

    def collection(self, name):
        if name == self.collection_name:
            raise RuntimeError("firestore outage")
        return FakeCollection()


class FakeDB:
    def __init__(self, advisory=None, symbol="nvda", status_exists=True):
        status = {"symbol": "NVDA"}
        if advisory is not None:
            status["thesis_advisory"] = advisory
        self.collections = {
            "bot_status": FakeCollection(
                {symbol: FakeDoc(status, exists=status_exists)}
            ),
            "sentinel_advisory_decisions": FakeCollection(),
            "bots": FakeCollection(),
        }

    def collection(self, name):
        return self.collections.setdefault(name, FakeCollection())


@pytest.fixture
def auth_client():
    session_id = "advisory-decision-session"
    main.authenticated_sessions[session_id] = datetime.now() + timedelta(hours=2)
    client = TestClient(main.app)
    client.cookies.set("dashboard_session", session_id)
    yield client
    main.authenticated_sessions.pop(session_id, None)


def _wire(monkeypatch, advisory=None):
    db = FakeDB(advisory)
    monkeypatch.setattr(main.dashboard_data, "db", db, raising=False)
    return db


URL = "/api/bot-status/NVDA/thesis-advisory/decision"


def test_post_requires_session_even_with_a_valid_api_key(monkeypatch):
    db = _wire(monkeypatch, _advisory())
    monkeypatch.setattr(main, "BOT_CONTROL_API_KEY", "machine-key")
    client = TestClient(main.app)
    client.headers.update({"X-API-Key": "machine-key"})

    res = client.post(URL, json={"decision": "dismiss", "reason": "not actionable"})

    assert res.status_code == 401
    assert res.json() == {"detail": "Unauthorized"}
    assert db.collection("sentinel_advisory_decisions").docs == {}


def test_reporting_feed_requires_a_session():
    res = TestClient(main.app).get("/api/sentinel-advisory-decisions")
    assert res.status_code == 401


def test_rejects_unknown_decision(auth_client, monkeypatch):
    _wire(monkeypatch, _advisory())
    res = auth_client.post(URL, json={"decision": "liquidate"})
    assert res.status_code == 400
    assert "accept_exit" in res.json()["detail"]


def test_dismiss_requires_a_reason(auth_client, monkeypatch):
    _wire(monkeypatch, _advisory())
    res = auth_client.post(URL, json={"decision": "dismiss"})
    assert res.status_code == 400
    assert res.json()["detail"] == "reason is required to dismiss"


def test_missing_status_document_is_404(auth_client, monkeypatch):
    monkeypatch.setattr(
        main.dashboard_data, "db", FakeDB(status_exists=False), raising=False
    )
    res = auth_client.post(URL, json={"decision": "dismiss", "reason": "flat"})
    assert res.status_code == 404
    assert "bot_status for NVDA not found" in res.json()["detail"]


def test_missing_advisory_is_404(auth_client, monkeypatch):
    monkeypatch.setattr(main.dashboard_data, "db", FakeDB(), raising=False)
    res = auth_client.post(URL, json={"decision": "dismiss", "reason": "flat"})
    assert res.status_code == 404


@pytest.mark.parametrize("status", ["OPERATOR_DECIDED", "EXPIRED"])
def test_decided_or_stale_advisory_cannot_be_decided_twice(auth_client, monkeypatch, status):
    _wire(monkeypatch, _advisory(status=status))
    res = auth_client.post(URL, json={"decision": "accept_exit"})
    assert res.status_code == 409
    assert res.json()["detail"] == "Advisory is no longer pending review"


def test_expected_eval_guard_rejects_replayed_verdict(auth_client, monkeypatch):
    _wire(monkeypatch, _advisory())
    res = auth_client.post(URL, json={
        "decision": "accept_exit",
        "expected_last_evaluated": "2026-11-27T12:30:00+00:00",
    })
    assert res.status_code == 409
    assert "changed since it was shown" in res.json()["detail"]


def test_accept_exit_records_verdict_and_returns_normal_command(auth_client, monkeypatch):
    db = _wire(monkeypatch, _advisory())
    res = auth_client.post(URL, json={
        "decision": "accept_exit",
        "decided_by": "operator-jane",
        "expected_last_evaluated": EVAL,
    })

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "success"
    assert body["decision"] == "accept_exit"
    assert body["decided_by"] == "operator-jane"
    assert body["decided_at"].endswith("+00:00")
    assert body["decision_record"].startswith("sentinel_advisory_decisions/nvda:")
    assert body["follow_up"]["endpoint"] == "/api/close-position"
    assert body["follow_up"]["method"] == "POST"
    assert body["follow_up"]["commands"][0] == {
        "symbol": "NVDA",
        "client_id": 4,
        "bucket_group": "upward",
        "bucket_id": 2,
        "close_covered_calls": False,
    }
    assert "No order was queued" in body["follow_up"]["note"]

    advisory = db.collection("bot_status").document("nvda").to_dict()["thesis_advisory"]
    assert advisory["status"] == "OPERATOR_DECIDED"
    assert advisory["decision"] == "accept_exit"
    assert advisory["decided_by"] == "operator-jane"
    assert advisory["decided_at"] == body["decided_at"]
    assert advisory["auto_executed"] is False
    assert advisory["flags"] == ["score decay"]  # other fields survive the update
    assert advisory["decided_session"]  # fingerprint, never a raw session id
    assert body["decided_by"] not in advisory["decided_session"]

    # The decision endpoint must not write a pending_command or touch fleet paths.
    assert "pending_command" not in db.collection("bots").document("bot_4").to_dict()


def test_harvest_now_forces_covered_call_buyback(auth_client, monkeypatch):
    db = _wire(monkeypatch, _advisory())
    res = auth_client.post(URL, json={"decision": "harvest_now"})
    assert res.status_code == 200, res.text
    assert res.json()["follow_up"]["close_covered_calls"] is True
    assert all(cmd["close_covered_calls"] is True
               for cmd in res.json()["follow_up"]["commands"])
    record = next(iter(db.collection("sentinel_advisory_decisions").docs.values())).to_dict()
    assert record["auto_executed"] is False
    assert record["action"] == "THESIS_INVALIDATION_EXIT"


def test_dismiss_is_decision_only(auth_client, monkeypatch):
    db = _wire(monkeypatch, _advisory())
    res = auth_client.post(URL, json={"decision": "dismiss", "reason": "position already flat"})
    assert res.status_code == 200, res.text
    assert res.json()["follow_up"] is None
    assert res.json()["decided_by"] == "operator"
    record = next(iter(db.collection("sentinel_advisory_decisions").docs.values())).to_dict()
    assert record["reason"] == "position already flat"


def test_advisory_without_targets_still_records_verdict(auth_client, monkeypatch):
    advisory = _advisory()
    advisory.pop("positions")
    advisory.pop("client_id")
    _wire(monkeypatch, advisory)
    res = auth_client.post(URL, json={"decision": "accept_exit"})
    assert res.status_code == 200, res.text
    assert res.json()["follow_up"]["commands"] == []
    assert "select the bucket" in res.json()["follow_up"]["note"]


def test_reporting_counts_and_filters(auth_client, monkeypatch):
    db = _wire(monkeypatch, _advisory())
    decisions = db.collection("sentinel_advisory_decisions")
    decisions.document("a").set({
        "decision": "accept_exit", "decided_at": "2026-11-28T13:00:00+00:00",
    })
    decisions.document("b").set({
        "decision": "dismiss", "decided_at": "2026-11-28T14:00:00+00:00",
    })
    decisions.document("c").set({
        "decision": "accept_exit", "decided_at": "2026-11-28T15:00:00+00:00",
    })

    res = auth_client.get("/api/sentinel-advisory-decisions?limit=2")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 3
    assert body["counts"] == {"accept_exit": 2, "dismiss": 1}
    assert len(body["decisions"]) == 2
    assert body["decisions"][0]["decided_at"] == "2026-11-28T15:00:00+00:00"

    filtered = auth_client.get("/api/sentinel-advisory-decisions?decision=DISMISS")
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["counts"] == {"dismiss": 1}


def test_reporting_limit_is_clamped(auth_client, monkeypatch):
    db = _wire(monkeypatch, _advisory())
    for idx in range(5):
        db.collection("sentinel_advisory_decisions").document(str(idx)).set({
            "decision": "dismiss", "decided_at": f"2026-11-28T1{idx}:00:00+00:00",
        })
    res = auth_client.get("/api/sentinel-advisory-decisions?limit=999")
    assert res.status_code == 200
    assert res.json()["total"] == 5
    assert len(res.json()["decisions"]) == 5


def test_session_fingerprint_handles_a_missing_session():
    assert main._decided_session_fingerprint(None) == ""
    assert len(main._decided_session_fingerprint("session")) == 12


def test_follow_up_skips_malformed_position_targets():
    advisory = _advisory()
    advisory["positions"] = [
        "not-a-dict",
        {"bucket_group": None, "bucket_id": 1},
        {"bucket_group": "upward", "bucket_id": None},
        {"bucket_group": "downward", "bucket_id": 3},
    ]
    follow_up = main._advisory_follow_up("NVDA", advisory, "accept_exit")
    assert [cmd["bucket_id"] for cmd in follow_up["commands"]] == [3]


def test_firestore_failure_is_a_500_on_decision(auth_client, monkeypatch):
    monkeypatch.setattr(
        main.dashboard_data, "db", ExplodingDB("bot_status"), raising=False
    )
    res = auth_client.post(URL, json={"decision": "accept_exit"})
    assert res.status_code == 500
    assert "Failed to record advisory decision" in res.json()["detail"]


def test_firestore_failure_is_a_500_on_reporting(auth_client, monkeypatch):
    monkeypatch.setattr(
        main.dashboard_data, "db",
        ExplodingDB("sentinel_advisory_decisions"), raising=False,
    )
    res = auth_client.get("/api/sentinel-advisory-decisions")
    assert res.status_code == 500
    assert "Failed to fetch advisory decisions" in res.json()["detail"]
