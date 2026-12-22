"""A running agent writes config on top of the file, never its own copy.

Review 2026-12-22 (docs/reviews/config-simplification-2026-12-22, V1/V4):
the dashboard Save, peer "Scan & save", cloud Verify and provider rescans used
to write the agent's in-memory config back to disk. That reverted every edit
macOS Settings or the CLI had saved since the agent started (they write the
file and wait for a restart), and persisted values that exist only for this
process (`serve --host`, a strategy adopted from the gateway).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from netllm_agent.app import create_app
from netllm_agent.service import AgentService
from netllm_core.config import (
    config_file_base,
    load_config,
    save_config,
    update_config_file,
)
from netllm_core.models import NetllmConfig


@pytest.fixture
def no_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    async def skip(self: Any, **_: Any) -> None:
        return None

    monkeypatch.setattr(AgentService, "refresh_local_backends", skip)


def _client(app: Any) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def _edit_file(path: Path, **routing: Any) -> None:
    """What macOS Settings / `netllm config import` do: edit the file only."""
    edited = load_config(path)
    for key, value in routing.items():
        setattr(edited.routing, key, value)
    save_config(edited, path)


def test_dashboard_save_keeps_edits_the_agent_has_not_loaded(
    tmp_path: Path, no_scan: None
) -> None:
    path = tmp_path / "config.toml"
    cfg = NetllmConfig()
    save_config(cfg, path)
    app = create_app(cfg, config_path=path)
    _edit_file(path, health_ttl_s=77)

    resp = _client(app).post(
        "/netllm/v1/admin/config", json={"routing": {"max_backend_failures": 7}}
    )
    assert resp.status_code == 200, resp.text

    saved = load_config(path)
    assert saved.routing.health_ttl_s == 77  # the other writer's edit survives
    assert saved.routing.max_backend_failures == 7  # the patch landed
    # Hot-apply is the patch only; the file edit still waits for a restart,
    # as macOS Settings tells its user.
    assert cfg.routing.max_backend_failures == 7
    assert cfg.routing.health_ttl_s != 77


def test_dashboard_save_does_not_persist_runtime_only_values(
    tmp_path: Path, no_scan: None
) -> None:
    path = tmp_path / "config.toml"
    on_disk = NetllmConfig()
    on_disk.agent.listen = "127.0.0.1:11400"
    save_config(on_disk, path)

    cfg = load_config(path)
    cfg.agent.listen = "0.0.0.0:11400"  # `netllm serve --host 0.0.0.0`
    app = create_app(cfg, config_path=path)
    app.state.service.apply_runtime_strategy("least_load")  # follow_gateway

    resp = _client(app).post(
        "/netllm/v1/admin/config", json={"routing": {"max_backend_failures": 7}}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["needs_restart"] is False

    saved = load_config(path)
    assert saved.agent.listen == "127.0.0.1:11400"
    assert saved.routing.default_strategy == on_disk.routing.default_strategy
    assert cfg.agent.listen == "0.0.0.0:11400"  # this process stays bound


def test_file_without_agent_id_keeps_the_running_identity(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[routing]\nhealth_ttl_s = 33\n", encoding="utf-8")
    live = NetllmConfig()
    live.agent.agent_id = "live0001"

    base = config_file_base(path, live)
    assert base.agent.agent_id == "live0001"
    assert base.routing.health_ttl_s == 33

    update_config_file(
        path, live, lambda c: setattr(c.routing, "max_backend_failures", 4)
    )
    saved = load_config(path)
    assert saved.agent.agent_id == "live0001"
    assert saved.routing.max_backend_failures == 4


def test_no_file_falls_back_to_the_live_copy(tmp_path: Path) -> None:
    live = NetllmConfig()
    live.routing.health_ttl_s = 41
    base = config_file_base(tmp_path / "missing.toml", live)
    assert base.routing.health_ttl_s == 41
    assert base is not live


@patch("netllm_discovery.lan.subnet_scan_agents", new_callable=AsyncMock)
def test_peer_scan_save_keeps_edits_the_agent_has_not_loaded(
    mock_scan: AsyncMock, tmp_path: Path, no_scan: None
) -> None:
    mock_scan.return_value = [
        {"agent_id": "peer-b", "listen_url": "http://10.0.0.5:11400", "role": "peer"}
    ]
    path = tmp_path / "config.toml"
    cfg = NetllmConfig()
    cfg.agent.listen = "0.0.0.0:11400"
    cfg.swarm.mdns = False
    save_config(cfg, path)
    app = create_app(cfg, config_path=path)
    _edit_file(path, health_ttl_s=77)

    with patch("netllm_discovery.lan.local_lan_ip", return_value="10.0.0.32"):
        resp = _client(app).post("/netllm/v1/admin/peers-scan?save=true")
    assert resp.status_code == 200, resp.text

    saved = load_config(path)
    assert saved.swarm.peers == ["http://10.0.0.5:11400"]
    assert saved.routing.health_ttl_s == 77
    assert cfg.swarm.peers == ["http://10.0.0.5:11400"]  # hot-applied too
