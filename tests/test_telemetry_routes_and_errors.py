"""Windowed ledger: failures, served model and task class (review 2026-12-22,
metrics Phase 0). Before this, failures reached only Prometheus, and the
ledger knew only the model name the client asked for."""

from __future__ import annotations

from netllm_agent.telemetry import (
    LEDGER_MAX_KEYS,
    LEDGER_OVERFLOW_KEY,
    RequestLedger,
)

NOW = 1_800_000_000.0


def _route(ledger: RequestLedger, **match: str) -> dict:
    rows = ledger.windows_payload(NOW)["by_route"]
    hits = [r for r in rows if all(r[k] == v for k, v in match.items())]
    assert len(hits) == 1, rows
    return hits[0]


def test_route_row_keys_on_served_model_and_scenario() -> None:
    ledger = RequestLedger(started_at=NOW)
    ledger.record(
        backend_id="b1",
        model="flash",
        served_model="Qwen4-35B",
        scenario="think",
        completion_tokens=5,
        now=NOW,
    )
    ledger.record(
        backend_id="b1",
        model="flash",
        served_model="Mistral-Nano",
        now=NOW,
    )
    qwen = _route(ledger, model="Qwen4-35B")
    assert qwen["backend_id"] == "b1" and qwen["scenario"] == "think"
    assert qwen["requests"]["60"] == 1
    assert _route(ledger, model="Mistral-Nano")["scenario"] == "default"
    # by_model still answers "what did clients ask for"
    assert ledger.windows_payload(NOW)["by_model"]["flash"]["requests"]["60"] == 2


def test_errors_are_counted_apart_from_requests() -> None:
    ledger = RequestLedger(started_at=NOW)
    ledger.record(backend_id="b1", model="m", served_model="m", now=NOW)
    ledger.record_error(backend_id="b1", model="m", served_model="m", now=NOW)
    ledger.record_error(backend_id="b1", model="m", served_model="m", now=NOW)
    payload = ledger.windows_payload(NOW)
    assert payload["by_backend"]["b1"]["requests"]["60"] == 1
    assert payload["by_backend"]["b1"]["errors"]["60"] == 2
    assert payload["by_model"]["m"]["errors"]["300"] == 2
    route = _route(ledger, model="m")
    assert route["requests"]["86400"] == 1 and route["errors"]["86400"] == 2


def test_route_dimension_is_capped() -> None:
    ledger = RequestLedger(started_at=NOW)
    for i in range(LEDGER_MAX_KEYS + 5):
        ledger.record(backend_id="b", model=f"m{i}", served_model=f"m{i}", now=NOW)
    payload = ledger.windows_payload(NOW)
    assert len(payload["by_route"]) == LEDGER_MAX_KEYS + 1
    assert payload["truncated"]["by_route"] == 5
    other = [r for r in payload["by_route"] if r["backend_id"] == LEDGER_OVERFLOW_KEY]
    assert other and other[0]["requests"]["60"] == 5
