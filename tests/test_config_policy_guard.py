"""A policy that pins all traffic to this machine is saved, with a warning.

Review 2026-12-22 V2: an empty-prefix policy without allow_cloud resolves
local_only, which skips LAN peers as well as cloud. One "Add policy" click
used to create exactly that, enabled.
"""

from __future__ import annotations

from netllm_core.config_guards import apply_config_guards
from netllm_core.models import NetllmConfig, RoutingPolicy
from netllm_core.routing_policy import resolve_routing


def _with(*policies: RoutingPolicy) -> NetllmConfig:
    cfg = NetllmConfig()
    cfg.routing.policies = list(policies)
    return cfg


def _warnings(cfg: NetllmConfig, previous: NetllmConfig | None = None) -> list[str]:
    out: list[str] = []
    apply_config_guards(cfg, previous=previous, warnings=out, patch={"routing": {}})
    return [w for w in out if "Routing policy" in w]


def test_the_behaviour_being_warned_about() -> None:
    cfg = _with(RoutingPolicy(name="p", api_format="openai"))
    decision = resolve_routing(
        cfg.routing, model="anything", api_format="openai", header_local_only=False
    )
    assert decision.local_only is True


def test_match_all_local_policy_warns() -> None:
    warns = _warnings(_with(RoutingPolicy(name="p", api_format="openai")))
    assert len(warns) == 1
    assert "'p'" in warns[0] and "every openai request" in warns[0]


def test_narrow_disabled_or_cloud_policies_do_not_warn() -> None:
    assert not _warnings(
        _with(
            RoutingPolicy(name="a", model_prefix="qwen", api_format="openai"),
            RoutingPolicy(name="b", source="honcho"),
            RoutingPolicy(name="c", api_format="openai", enabled=False),
            RoutingPolicy(name="d", api_format="openai", allow_cloud=True),
        )
    )


def test_unchanged_policy_is_not_reported_on_every_save() -> None:
    policy = RoutingPolicy(name="p", api_format="openai")
    assert not _warnings(_with(policy), previous=_with(policy))


def test_other_sections_do_not_re_run_the_check() -> None:
    out: list[str] = []
    apply_config_guards(_with(RoutingPolicy(name="p")), warnings=out, patch={"ui": {}})
    assert not [w for w in out if "Routing policy" in w]
