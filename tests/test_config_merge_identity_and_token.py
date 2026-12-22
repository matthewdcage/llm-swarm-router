"""Merge rules for the swarm token and server-owned identity.

Review 2026-12-22 V3: an empty value meant "keep", so no surface could remove
a token; macOS "Require cluster token" off was a silent no-op.
"""

from __future__ import annotations

from pathlib import Path

from netllm_cli.config_json import import_config
from netllm_core.config_guards import apply_config_guards
from netllm_core.config_merge import apply_config_patch
from netllm_core.models import NetllmConfig, load_config, save_config


def _secured() -> NetllmConfig:
    cfg = NetllmConfig()
    cfg.swarm.cluster_token = "old-token"
    cfg.swarm.require_token_for_inference = True
    return cfg


def test_omitted_or_null_token_is_kept() -> None:
    cfg = _secured()
    assert (
        apply_config_patch(cfg, {"swarm": {"mdns": False}}).swarm.cluster_token
        == "old-token"
    )
    assert apply_config_patch(
        cfg, {"swarm": {"cluster_token": None}}
    ).swarm.cluster_token == ("old-token")


def test_new_token_replaces_and_empty_removes() -> None:
    cfg = _secured()
    assert apply_config_patch(
        cfg, {"swarm": {"cluster_token": " new "}}
    ).swarm.cluster_token == ("new")
    assert (
        apply_config_patch(cfg, {"swarm": {"cluster_token": ""}}).swarm.cluster_token
        == ""
    )


def test_removal_warns_about_open_lan() -> None:
    before = _secured()
    after = apply_config_patch(before, {"swarm": {"cluster_token": ""}})
    warnings: list[str] = []
    apply_config_guards(after, previous=before, warnings=warnings, patch={"swarm": {}})
    assert any("Cluster token removed" in w for w in warnings)

    unchanged: list[str] = []
    apply_config_guards(
        before, previous=before, warnings=unchanged, patch={"swarm": {}}
    )
    assert not any("Cluster token removed" in w for w in unchanged)


def test_macos_toggle_off_clears_the_file(tmp_path: Path) -> None:
    """What macOS Settings sends with "Require cluster token" off."""
    path = tmp_path / "config.toml"
    save_config(_secured(), path)
    exported = load_config(path).model_dump(mode="json")
    exported["swarm"]["cluster_token"] = ""
    import_config(exported, path)
    assert load_config(path).swarm.cluster_token == ""


def test_import_never_copies_another_machines_identity(tmp_path: Path) -> None:
    """`config export` on machine A, `config import` on machine B."""
    path = tmp_path / "config.toml"
    mine = NetllmConfig()
    mine.agent.agent_id = "machineb"
    mine.agent.hostname = "host-b"
    save_config(mine, path)

    theirs = NetllmConfig()
    theirs.agent.agent_id = "machinea"
    theirs.agent.hostname = "host-a"
    theirs.routing.health_ttl_s = 55
    import_config(theirs.model_dump(mode="json"), path)

    saved = load_config(path)
    assert saved.agent.agent_id == "machineb"
    assert saved.agent.hostname == "host-b"
    assert saved.routing.health_ttl_s == 55
