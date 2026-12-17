"""What a caller presents must not open, or leak into, a cloud route.

The legacy cloud route builds a request-scoped row from the caller's own key.
It used to accept any bearer token that was not ``netllm-*``, so a request for
a model nobody serves sent the prompt *and* a local credential to the vendor.

Every test runs against FakeFarm stand-ins at the vendors' real base URLs, so
"nothing was sent" is observed on the (fake) wire. An address the farm does
not know raises ``ConnectError``; no test here can reach a real provider.
"""

from __future__ import annotations

import os
from typing import Any
from unittest import mock

import pytest
from drivers import PATHS, contract_environment
from netllm_core.models import ANTHROPIC_CLOUD_BASE_URL, OPENAI_CLOUD_BASE_URL

MSG_PATHS = ("messages_ns", "messages_s")
OPENAI_PATHS = tuple(p for p in PATHS if p not in MSG_PATHS)

LOCAL_MODEL = "farm-chat"
UNKNOWN = "no-such-model-anywhere"
UNKNOWN_EMB = "no-such-embed-model-anywhere"

# Deliberately vendor-shaped: the shape check alone would let them through.
CLUSTER_TOKEN = "sk-ant-cluster-token"
CLUSTER_TOKEN_OPENAI = "sk-cluster-token"
MOONSHOT_URL = "https://api.moonshot.ai/anthropic"


def _scenario(**sections: Any) -> dict[str, Any]:
    return {
        "backends": [
            {"name": "alpha", "models": [LOCAL_MODEL]},
            {
                "name": "oaicloud",
                "url": OPENAI_CLOUD_BASE_URL,
                "models": [UNKNOWN, UNKNOWN_EMB],
                "configured": False,
                "local": False,
            },
            {
                "name": "antcloud",
                "api_format": "anthropic",
                "url": ANTHROPIC_CLOUD_BASE_URL,
                "models": [UNKNOWN],
                "configured": False,
                "local": False,
            },
        ],
        "routing": {"default_strategy": "failover", **sections.pop("routing", {})},
        "cloud": {"enabled": True, "fallback": "cloud", **sections.pop("cloud", {})},
        **sections,
    }


def _request(path: str, token: str | None) -> dict[str, Any]:
    body: dict[str, Any]
    if path == "emb":
        body = {"model": UNKNOWN_EMB, "input": "private"}
    elif path.startswith("responses"):
        body = {"model": UNKNOWN, "input": "private"}
    else:
        body = {"model": UNKNOWN, "messages": [{"role": "user", "content": "private"}]}
    if path in MSG_PATHS:
        body["max_tokens"] = 16
    headers = {}
    if token is not None:
        headers = {"authorization": f"Bearer {token}", "x-api-key": token}
    return {"path": path, "headers": headers, "body": body}


def _drive(
    path: str, token: str | None, scenario: dict[str, Any], **env: str
) -> tuple[Any, list[dict[str, Any]]]:
    with (
        contract_environment(scenario) as ctx,
        mock.patch.dict(os.environ, env),
    ):
        result = ctx.drive(_request(path, token))
        # A keyless Anthropic-dialect row is health-probed with a canned POST
        # (no key, no prompt). Only calls for the requested model are ours.
        calls = ctx.farm.inference_calls()
        return result, [c for c in calls if c["model"] in (UNKNOWN, UNKNOWN_EMB)]


def _assert_local_refusal(path: str, result: Any) -> None:
    assert result.frames is None, "a refusal must be a real HTTP error"
    message = result.body["error"]["message"]
    if path in MSG_PATHS:
        # D11: Messages reads "no model, no credential" as a local 401.
        assert result.status == 401
        assert "ANTHROPIC_API_KEY required" in message
    else:
        assert result.status == 404
        assert "not found on any backend" in message


# --- a local credential never leaves --------------------------------------


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "token",
    [
        "local-dev",
        "anything",
        "netllm-local",
        "netllm-codex",
        "sk-or-v1-caller",  # OpenRouter's key, not OpenAI's or Anthropic's
    ],
)
def test_token_that_is_not_the_vendors_key_stays_here(path: str, token: str) -> None:
    result, calls = _drive(path, token, _scenario())
    assert calls == []
    _assert_local_refusal(path, result)


@pytest.mark.parametrize("path", PATHS)
def test_cluster_token_is_never_sent_to_a_cloud(path: str) -> None:
    token = CLUSTER_TOKEN if path in MSG_PATHS else CLUSTER_TOKEN_OPENAI
    result, calls = _drive(path, token, _scenario(swarm={"cluster_token": token}))
    assert calls == []
    _assert_local_refusal(path, result)


@pytest.mark.parametrize("path", ["chat_ns", "messages_ns"])
@pytest.mark.parametrize("held_by", ["source", "backend", "engine_env", "provider"])
def test_key_this_agent_holds_for_something_else_stays_here(
    path: str, held_by: str
) -> None:
    token = "sk-ant-held" if path in MSG_PATHS else "sk-held"
    env: dict[str, str] = {}
    scenario = _scenario()
    if held_by == "source":
        scenario["routing"]["sources"] = [{"id": "cli", "secret": token}]
    elif held_by == "engine_env":
        env["OMLX_API_KEY"] = token
    elif held_by == "provider":
        scenario["cloud"]["providers"] = {"moonshot": {"api_key": token}}
    else:
        scenario["routing"]["backends"] = [
            {"base_url": "http://alpha.farm/v1", "api_key": token}
        ]
    result, calls = _drive(path, token, scenario, **env)
    assert calls == []
    _assert_local_refusal(path, result)


@pytest.mark.parametrize("path", OPENAI_PATHS)
def test_anthropic_key_is_not_sent_to_openai(path: str) -> None:
    result, calls = _drive(path, "sk-ant-caller", _scenario())
    assert calls == []
    _assert_local_refusal(path, result)


@pytest.mark.parametrize("path", MSG_PATHS)
def test_openai_key_is_not_sent_to_anthropic(path: str) -> None:
    result, calls = _drive(path, "sk-proj-caller", _scenario())
    assert calls == []
    _assert_local_refusal(path, result)


@pytest.mark.parametrize("path", ["chat_ns", "messages_ns"])
def test_local_token_in_the_environment_stays_here(path: str) -> None:
    """``OPENAI_API_KEY=<any local router's token>`` is ordinary client wiring
    the agent can inherit; it is not a key for the vendor either."""
    result, calls = _drive(
        path,
        None,
        _scenario(),
        OPENAI_API_KEY="local-dev",
        ANTHROPIC_API_KEY="local-dev",
    )
    assert calls == []
    _assert_local_refusal(path, result)


@pytest.mark.parametrize("path", ["chat_ns", "messages_ns"])
@pytest.mark.parametrize("env_key", ["netllm-local", "sk-ant-cluster-token"])
def test_enabled_provider_does_not_send_a_mesh_credential(
    path: str, env_key: str
) -> None:
    """The configured path has the same rule: an enabled provider whose key
    resolves to a mesh credential is keyless, so it gets no row."""
    result, calls = _drive(
        path,
        None,
        _scenario(
            swarm={"cluster_token": CLUSTER_TOKEN},
            cloud={
                "providers": {
                    "openai": {"enabled": True},
                    "anthropic": {"enabled": True},
                }
            },
        ),
        OPENAI_API_KEY=env_key,
        ANTHROPIC_API_KEY=env_key,
    )
    assert calls == []
    _assert_local_refusal(path, result)


# --- keyless [[routing.backends]] rows borrow the caller's key -------------


def _keyless_row(url: str, *, local: bool) -> dict[str, Any]:
    scenario = _scenario(
        routing={
            "backends": [
                {
                    "base_url": url,
                    "provider": "custom",
                    "api_format": "anthropic",
                    "local": local,
                }
            ]
        }
    )
    scenario["backends"].append(
        {
            "name": "keyless",
            "api_format": "anthropic",
            "url": url,
            "models": [UNKNOWN],
            "configured": False,
            "local": local,
        }
    )
    return scenario


@pytest.mark.parametrize("path", MSG_PATHS)
def test_keyless_anthropic_row_gets_only_an_anthropic_key(path: str) -> None:
    scenario = _keyless_row(ANTHROPIC_CLOUD_BASE_URL, local=False)
    scenario["backends"] = [b for b in scenario["backends"] if b["name"] != "antcloud"]
    result, calls = _drive(path, "local-dev", scenario)
    assert calls == []
    _assert_local_refusal(path, result)

    _, calls = _drive(path, "sk-ant-caller", scenario)
    assert [c["headers"]["x-api-key"] for c in calls] == ["sk-ant-caller"]


@pytest.mark.parametrize("token", ["local-dev", "sk-ant-caller"])
def test_keyless_row_at_another_cloud_never_gets_the_callers_key(token: str) -> None:
    scenario = _keyless_row(MOONSHOT_URL, local=False)
    # With a real Anthropic key the Anthropic route would legitimately serve;
    # switch it off so the only question left is what Moonshot is sent.
    scenario["cloud"]["providers"] = {"anthropic": {"enabled": False}}
    _, calls = _drive("messages_ns", token, scenario)
    assert calls == []


def test_keyless_custom_row_still_gets_the_callers_key_but_not_the_cluster_token() -> (
    None
):
    """A hand-configured Anthropic-dialect server on the LAN authenticates
    callers itself, so pass-through stays; the mesh secret does not."""
    scenario = _keyless_row("http://keyless.farm", local=True)
    _, calls = _drive("messages_ns", "caller", scenario)
    assert [c["headers"]["x-api-key"] for c in calls] == ["caller"]

    scenario["swarm"] = {"cluster_token": "mesh-secret"}
    result, calls = _drive("messages_ns", "mesh-secret", scenario)
    assert calls == []
    assert result.status == 401


# --- a provider switched off is off ----------------------------------------


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("key_from", ["caller", "env"])
def test_disabled_provider_disables_the_legacy_route(path: str, key_from: str) -> None:
    provider = "anthropic" if path in MSG_PATHS else "openai"
    key = "sk-ant-real" if path in MSG_PATHS else "sk-real"
    env = {"OPENAI_API_KEY": key, "ANTHROPIC_API_KEY": key} if key_from == "env" else {}
    result, calls = _drive(
        path,
        key if key_from == "caller" else None,
        _scenario(cloud={"providers": {provider: {"enabled": False}}}),
        **env,
    )
    assert calls == []
    assert result.status == 404
    assert UNKNOWN in result.body["error"]["message"] or (
        UNKNOWN_EMB in result.body["error"]["message"]
    )
    assert "not found on any backend" in result.body["error"]["message"]


@pytest.mark.parametrize("path", MSG_PATHS)
def test_disabled_provider_without_a_key_does_not_ask_for_one(path: str) -> None:
    """A key could not help while the provider is off, so "API key required"
    would send the caller after the wrong problem."""
    result, calls = _drive(
        path,
        "local-dev",
        _scenario(cloud={"providers": {"anthropic": {"enabled": False}}}),
    )
    assert calls == []
    assert result.status == 404
    assert result.body["error"]["type"] == "not_found_error"


# --- and a genuine key still works -----------------------------------------


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("key_from", ["caller", "env", "env_behind_local_token"])
@pytest.mark.parametrize("other_provider_off", [False, True])
def test_genuine_key_still_reaches_its_own_vendor(
    path: str, key_from: str, other_provider_off: bool
) -> None:
    messages = path in MSG_PATHS
    key = "sk-ant-genuine" if messages else "sk-proj-genuine"
    env = (
        {}
        if key_from == "caller"
        else {("ANTHROPIC_API_KEY" if messages else "OPENAI_API_KEY"): key}
    )
    token = {"caller": key, "env": None, "env_behind_local_token": "local-dev"}
    other = "openai" if messages else "anthropic"
    cloud = {"providers": {other: {"enabled": False}}} if other_provider_off else {}
    result, calls = _drive(path, token[key_from], _scenario(cloud=cloud), **env)
    assert result.status == 200
    assert [c["backend"] for c in calls] == ["antcloud" if messages else "oaicloud"]
    sent = calls[0]["headers"]
    assert (sent["x-api-key"] if messages else sent["authorization"]) == (
        key if messages else f"Bearer {key}"
    )
