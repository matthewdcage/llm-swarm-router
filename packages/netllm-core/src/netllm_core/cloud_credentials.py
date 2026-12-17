"""Which credentials may be sent to which cloud provider.

A caller's token reaches the router for several reasons: it is the mesh's
cluster token, a virtual source key, whatever string a client insists on
("local-dev"), or a genuine vendor key meant for optional cloud failover.
Only the last may ever leave for a vendor, and only for *its* vendor -- a
request that carries the wrong one leaks both the credential and the prompt.

Every path that could put a credential the operator did not assign to a cloud
row on the wire asks this module first. It only answers questions about keys;
whether cloud routing is allowed at all is ``routing_policy``'s business.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from netllm_core.cloud_providers import CLOUD_PROVIDERS, get_provider_spec
from netllm_core.local_providers import LOCAL_PROVIDERS
from netllm_core.models import NetllmConfig
from netllm_core.source_identity import is_netllm_placeholder_key

__all__ = [
    "cloud_provider_for_url",
    "is_mesh_credential",
    "is_usable_provider_key",
    "looks_like_provider_key",
]


def cloud_provider_for_url(base_url: str) -> str | None:
    """Registry id of the cloud provider serving ``base_url``, by host."""
    host = urlsplit(base_url).hostname
    if not host:
        return None
    for provider_id, spec in CLOUD_PROVIDERS.items():
        for endpoint in spec.endpoints.values():
            for url in (endpoint.openai_base_url, endpoint.anthropic_base_url):
                if url and urlsplit(url).hostname == host:
                    return provider_id
    return None


def looks_like_provider_key(provider_id: str, key: str) -> bool:
    """True when ``key`` has the shape this provider's own keys have.

    The longest matching prefix in the registry wins, so a key that also
    starts with a broader vendor's prefix belongs to the narrower one only.
    False for a provider with no declared prefix: an unrecognizable key is
    never assumed to be genuine.
    """
    prefix = ""
    owner = ""
    for candidate_id, spec in CLOUD_PROVIDERS.items():
        candidate = spec.api_key_prefix
        if candidate and key.startswith(candidate) and len(candidate) > len(prefix):
            prefix, owner = candidate, candidate_id
    return owner == provider_id and len(key) > len(prefix)


def is_mesh_credential(config: NetllmConfig, key: str) -> bool:
    """True for a credential that only means something inside this mesh: a
    ``netllm-*`` virtual key, the cluster token, or a source's secret."""
    if is_netllm_placeholder_key(key):
        return True
    secrets = {config.swarm.cluster_token.strip()}
    secrets.update(source.resolve_secret() for source in config.routing.sources)
    return bool(key) and key in secrets


def _keys_held_for_others(config: NetllmConfig, provider_id: str) -> set[str]:
    """Keys this agent holds for an engine or a vendor other than
    ``provider_id``.

    A configured row that borrows ``provider_id``'s own env var does not
    claim that key: the variable says whose key it is.
    """
    spec = get_provider_spec(provider_id)
    own_env = spec.api_key_env if spec else ""
    keys: set[str] = set()
    for row in config.routing.backends:
        if cloud_provider_for_url(row.base_url) == provider_id:
            continue
        if row.api_key or row.api_key_env != own_env:
            keys.add(row.resolve_api_key())
    for other_id, provider in config.cloud.providers.items():
        if other_id == provider_id:
            continue
        keys.add(provider.api_key)
        if provider.api_key_env and provider.api_key_env != own_env:
            keys.add(os.environ.get(provider.api_key_env, ""))
    for other in (*CLOUD_PROVIDERS.values(), *LOCAL_PROVIDERS.values()):
        if other.api_key_env and other.api_key_env != own_env:
            keys.add(os.environ.get(other.api_key_env, ""))
    keys.discard("")
    return keys


def is_usable_provider_key(config: NetllmConfig, provider_id: str, key: str) -> bool:
    """May ``key`` -- from a caller, or from the agent's environment -- be
    sent to ``provider_id`` as its API key?

    Shape is necessary but not sufficient: nothing stops an operator from
    choosing a vendor-shaped cluster token or engine key, so a key this
    config already assigns to something else is refused as well.
    """
    return (
        looks_like_provider_key(provider_id, key)
        and not is_mesh_credential(config, key)
        and key not in _keys_held_for_others(config, provider_id)
    )
