"""The Pi extension `netllm connect pi-agent` installs, run under real node.

`harness_files/pi/netllm.js` has no imports from Pi, so a driver can stand in
for Pi's side of `registerProvider()` / `refreshModels()` while the extension
talks HTTP to a stub router. Pi's refresh contract (a restore pass with
`allowNetwork: false`, then the real one; a throw keeps the restored list) is
what the driver replays.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from netllm_cli.commands.connect import _HARNESS_FILES

_EXTENSION = _HARNESS_FILES / "pi" / "netllm.js"

# argv[2] is a JSON list of steps. An object is a request to route through
# `auto`; state carries over between them, as on a Pi session branch. "refresh"
# replays Pi's two passes. Any other string is a URL the driver fetches, to
# change the stub in between.
_DRIVER = """
import extension from "./netllm.mjs";
let provider, auto, state;
await extension({
  registerProvider: (id, config) => (provider = { id, ...config }),
  ...(!process.env.OLD_PI && { registerVirtualModel: (model) => (auto = model) }),
});
const out = { registered: provider, auto, refreshes: [], routes: [] };
const find = (_, id) => provider.models?.find((m) => m.id === id);
for (const step of JSON.parse(process.argv[2])) {
  if (typeof step === "object") {
    const named = (id) => id && { model: { provider: "netllm", id } };
    const { failed, previous } = step;
    const request = { ...step, failed: named(failed), previous: named(previous) };
    if (step.reason !== "direct") request.state = state;
    try {
      const route = await auto.route(request, { modelRegistry: { find } });
      state = route.state ?? state;
      out.routes.push(route.model?.id ?? null);
    } catch (error) {
      out.routes.push(`error: ${error.message}`);
    }
    continue;
  }
  if (step !== "refresh") { await fetch(step); continue; }
  const signal = new AbortController().signal;
  const restored = await provider.refreshModels({ allowNetwork: false, signal });
  try {
    const credential = { type: "api_key", key: "resolved-key" };
    const context = { allowNetwork: true, credential, signal };
    const models = await provider.refreshModels(context);
    out.refreshes.push({ models });
  } catch (error) {
    out.refreshes.push({ models: restored, error: error.message });
  }
}
console.log(JSON.stringify(out));
"""


def _chat(*ids: str) -> list[dict[str, Any]]:
    return [{"id": i, "object": "model", "capability": "chat"} for i in ids]


class _Router:
    """Stub `/v1/models`. `GET /next` moves on to the next canned catalog."""

    def __init__(self, *catalogs: Any) -> None:
        self.keys: list[str | None] = []
        # (model, scope) rows reported as loaded; None is a router without the endpoint.
        self.loaded: list[tuple[str, str]] | None = []
        remaining = list(catalogs)
        router = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/netllm/v1/model-state":
                    rows = [
                        {"model": m, "scope": s, "loaded": True}
                        for m, s in router.loaded or []
                    ]
                    rows.append({"model": "on-disk", "scope": "local", "loaded": False})
                    self.send_response(404 if router.loaded is None else 200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"rows": rows}).encode())
                    return
                if self.path == "/next":
                    remaining.pop(0)
                else:
                    assert self.path == "/v1/models"
                    router.keys.append(self.headers.get("Authorization"))
                catalog = remaining[0]
                self.send_response(500 if catalog is None else 200)
                self.end_headers()
                self.wfile.write(json.dumps({"data": catalog}).encode())

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.root = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _Pi:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.router: _Router | None = None
        shutil.copy(_EXTENSION, home / "netllm.mjs")
        (home / "driver.mjs").write_text(_DRIVER, encoding="utf-8")

    def serve(self, *catalogs: Any) -> _Router:
        self.router = _Router(*catalogs)
        return self.router

    def configure(self, base: str, **provider: Any) -> None:
        config = {"providers": {"netllm": {"baseUrl": f"{base}/v1", **provider}}}
        (self.home / "models.json").write_text(json.dumps(config), encoding="utf-8")

    def run(self, *steps: Any, **env: str) -> dict[str, Any]:
        base = {k: v for k, v in os.environ.items() if k != "PI_OFFLINE"}
        result = subprocess.run(
            ["node", "driver.mjs", json.dumps(steps)],
            cwd=self.home,
            env={**base, "PI_CODING_AGENT_DIR": str(self.home), **env},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)


@pytest.fixture
def pi(tmp_path: Path) -> Iterator[_Pi]:
    instance = _Pi(tmp_path)
    yield instance
    if instance.router is not None:
        instance.router.stop()


def _ids(result: dict[str, Any]) -> list[str]:
    return [m["id"] for m in result.get("models", [])]


def test_lists_only_the_routers_chat_models(pi: _Pi) -> None:
    router = pi.serve(
        [
            *_chat("Qwen4-35B-A3B-oQ4e-mtp"),
            {"id": "bge-m3", "capability": "embedding"},
            {"id": "parakeet", "capability": "audio"},
            {"id": "from-an-older-router"},
            {"id": "evil\u001b[2J", "capability": "chat"},
        ]
    )
    pi.configure(router.root)
    registered = pi.run()["registered"]
    assert registered["id"] == "netllm"
    assert _ids(registered) == ["Qwen4-35B-A3B-oQ4e-mtp", "from-an-older-router"]


def test_undescribed_model_gets_safe_defaults(pi: _Pi) -> None:
    router = pi.serve(_chat("new-model"))
    pi.configure(router.root)
    (model,) = pi.run()["registered"]["models"]
    assert model["input"] == ["text"]
    assert model["reasoning"] is False
    assert (model["contextWindow"], model["maxTokens"]) == (128_000, 8_192)
    assert model["compat"]["maxTokensField"] == "max_tokens"


def test_refresh_follows_added_and_removed_models(pi: _Pi) -> None:
    router = pi.serve(_chat("a", "b"), _chat("b", "c"))
    pi.configure(router.root)
    result = pi.run("refresh", f"{router.root}/next", "refresh")
    assert _ids(result["registered"]) == ["a", "b"]
    assert [_ids(r) for r in result["refreshes"]] == [["a", "b"], ["b", "c"]]


def test_hand_written_entries_describe_but_do_not_add_models(pi: _Pi) -> None:
    router = pi.serve(_chat("Foo", "foo", "Bar"))
    entry = {
        "name": "My Foo",
        "contextWindow": 262_144,
        "input": ["text", "image"],
        "reasoning": True,
        "thinkingLevelMap": {"xhigh": "max"},
        "compat": {"supportsReasoningEffort": True},
    }
    pi.configure(
        router.root,
        compat={"supportsUsageInStreaming": False},
        models=[{"id": "foo", **entry}, {"id": "not-served", "name": "Gone"}],
    )
    models = {m["id"]: m for m in pi.run()["registered"]["models"]}
    assert set(models) == {"Foo", "foo", "Bar"}
    for described in (models["foo"], models["Foo"]):
        assert described["contextWindow"] == 262_144
        assert described["input"] == ["text", "image"]
        assert described["thinkingLevelMap"] == {"xhigh": "max"}
        assert described["compat"]["supportsReasoningEffort"] is True
        assert described["compat"]["supportsUsageInStreaming"] is False
        assert described["compat"]["maxTokensField"] == "max_tokens"
    # Case variants share limits, but two rows must not share a name.
    assert (models["foo"]["name"], models["Foo"]["name"]) == ("My Foo", "Foo")
    assert models["Bar"]["reasoning"] is False


def test_router_down_uses_hand_written_then_last_known_list(pi: _Pi) -> None:
    router = pi.serve(_chat("live"))
    pi.configure("http://127.0.0.1:1", models=[{"id": "by-hand"}])
    result = pi.run("refresh")
    assert _ids(result["registered"]) == ["by-hand"]
    assert _ids(result["refreshes"][0]) == ["by-hand"]
    assert result["refreshes"][0]["error"]

    pi.configure(router.root, models=[{"id": "by-hand"}])
    assert _ids(pi.run()["registered"]) == ["live"]
    router.stop()
    result = pi.run("refresh")
    assert _ids(result["registered"]) == ["live"]
    assert _ids(result["refreshes"][0]) == ["live"]
    assert result["refreshes"][0]["error"]
    pi.router = None

    # Another router's list is not this one's "last known".
    pi.configure("http://127.0.0.1:1", models=[{"id": "by-hand"}])
    assert _ids(pi.run()["registered"]) == ["by-hand"]


@pytest.mark.parametrize("bad", [None, [], [{"id": "e", "capability": "embedding"}]])
def test_a_bad_answer_keeps_the_last_known_list(pi: _Pi, bad: Any) -> None:
    """HTTP 500, or a router that has not finished its first scan."""
    router = pi.serve(_chat("a"), bad)
    pi.configure(router.root)
    result = pi.run(f"{router.root}/next", "refresh")
    assert _ids(result["refreshes"][0]) == ["a"]
    assert result["refreshes"][0]["error"]


def test_no_router_and_no_config_still_registers(pi: _Pi) -> None:
    registered = pi.run(PI_OFFLINE="1")["registered"]
    assert registered["baseUrl"] == "http://127.0.0.1:11400/v1"
    assert registered["apiKey"] == "netllm-pi-agent"
    assert "models" not in registered


def test_models_json_with_comments_and_its_key_are_honoured(pi: _Pi) -> None:
    router = pi.serve(_chat("a"))
    (pi.home / "models.json").write_text(
        '{ // my config\n "providers": {"netllm": {\n'
        f'  "baseUrl": "{router.root}/v1", "apiKey": "$ROUTER_KEY",\n'
        '  "models": [{"id": "a", "contextWindow": 4096},],\n } } }\n',
        encoding="utf-8",
    )
    registered = pi.run("refresh", ROUTER_KEY="from-env")["registered"]
    assert registered["models"][0]["contextWindow"] == 4096
    # models.json owns the key: an extension key would silently replace it.
    assert "apiKey" not in registered
    assert router.keys == ["Bearer from-env", "Bearer resolved-key"]


def test_secrets_are_not_cached(pi: _Pi) -> None:
    router = pi.serve(_chat("a"))
    pi.configure(router.root, apiKey="s3cret")
    pi.run("refresh")
    cache = json.loads((pi.home / "netllm-models.json").read_text(encoding="utf-8"))
    assert cache == {"baseUrl": f"{router.root}/v1", "ids": ["a"]}


_USER = {"reason": "user", "thinkingLevel": "medium"}


def _retry(failed: str) -> dict[str, str]:
    return {"reason": "retry", "thinkingLevel": "medium", "failed": failed}


def _prefer(pi: _Pi, *ids: str) -> None:
    (pi.home / "settings.json").write_text(
        json.dumps({"netllmAuto": ids}), encoding="utf-8"
    )


def test_auto_prefers_then_falls_back_to_what_is_running_here(pi: _Pi) -> None:
    router = pi.serve(
        _chat("on-disk", "mac", "gpu", "wanted"), _chat("on-disk", "mac", "gpu")
    )
    router.loaded = [("mac", "remote"), ("bge-m3", "local"), ("gpu", "local")]
    pi.configure(router.root)
    assert pi.run(_USER)["routes"] == ["gpu"]
    _prefer(pi, "WANTED")
    assert pi.run(_USER)["routes"] == ["wanted"]
    # The preferred model leaves the list in the middle of a session.
    assert pi.run(_USER, f"{router.root}/next", _USER)["routes"] == ["wanted", "gpu"]


def test_auto_moves_on_when_a_listed_model_fails_and_stays_there(pi: _Pi) -> None:
    router = pi.serve(_chat("wanted", "gpu", "mac"))
    router.loaded = [("wanted", "remote"), ("mac", "remote"), ("gpu", "local")]
    pi.configure(router.root)
    _prefer(pi, "wanted")
    tool = {"reason": "continuation", "thinkingLevel": "medium"}
    compaction = {"reason": "direct", "thinkingLevel": "medium", "previous": "gpu"}
    routes = pi.run(_USER, _retry("wanted"), tool, _USER, compaction)["routes"]
    assert routes == ["wanted", "gpu", "gpu", "gpu", "gpu"]
    # Every candidate gets a turn before the first is tried again.
    routes = pi.run(_USER, _retry("wanted"), _retry("gpu"), _retry("mac"))["routes"]
    assert routes == ["wanted", "gpu", "mac", "wanted"]


def test_auto_counts_a_single_model_server_as_running(pi: _Pi) -> None:
    """The router cannot ask SGLang or FreeToken whether a model is loaded."""

    def listed(model: str, engine: str) -> dict[str, Any]:
        return {**_chat(model)[0], "scope": "local", "owned_by": engine}

    ollama = listed("pulled", "ollama")
    router = pi.serve(
        [ollama, listed("on-disk", "strata"), listed("flash", "freetoken")], [ollama]
    )
    router.loaded = [("mac", "remote")]
    pi.configure(router.root)
    routes = pi.run(_USER, f"{router.root}/next", _USER)["routes"]
    assert routes[0] == "flash"
    assert routes[1].startswith("error: netllm: no preferred model")


def test_auto_follows_a_model_started_after_pi(pi: _Pi) -> None:
    router = pi.serve(_chat("old"), _chat("new"))
    router.loaded = [("old", "local"), ("new", "local")]
    pi.configure(router.root)
    assert pi.run(_USER, f"{router.root}/next", _USER)["routes"] == ["old", "new"]


def test_auto_is_offered_without_a_router_and_never_guesses(pi: _Pi) -> None:
    pi.configure("http://127.0.0.1:1", models=[{"id": "by-hand"}])
    result = pi.run(_USER)
    assert (result["auto"]["provider"], result["auto"]["id"]) == ("netllm", "auto")
    assert result["routes"][0].startswith("error: netllm: cannot read the model list")
    # Nothing known to be running: not a reason to load some listed model.
    router = pi.serve(_chat("on-disk"))
    router.loaded = None
    pi.configure(router.root)
    assert pi.run(_USER)["routes"][0].startswith("error: netllm: no preferred model")


def test_a_router_model_called_auto_gives_way(pi: _Pi) -> None:
    router = pi.serve(_chat("auto", "a"))
    pi.configure(router.root)
    assert _ids(pi.run()["registered"]) == ["a"]


def test_pi_without_virtual_models_still_gets_the_list(pi: _Pi) -> None:
    router = pi.serve(_chat("a"))
    pi.configure(router.root)
    result = pi.run(OLD_PI="1")
    assert "auto" not in result
    assert _ids(result["registered"]) == ["a"]
