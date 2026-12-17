# Editor integration

Point AI coding tools at your local **netllm** agent instead of a cloud API.

## Prerequisites

```bash
./netllm serve          # agent on http://127.0.0.1:11400
./netllm models         # note an exact model ID from the table
curl -sf http://127.0.0.1:11400/health && echo ok
```

Shared client env:

```bash
export OPENAI_BASE_URL=http://127.0.0.1:11400/v1
export OPENAI_API_KEY=netllm-local
```

## Client configuration (all tools)

Use the same pattern for **Cursor, Claude Code, Codex, Honcho, Hermes Agent, Pi, Continue, Cline, curl, and custom apps**:

| Setting | Value |
|---------|--------|
| OpenAI-compatible base URL | `http://127.0.0.1:11400/v1` on the same machine, `http://<gateway-ip>:11400/v1` for a LAN gateway, or `http://host.docker.internal:11400/v1` when the client runs in Docker and netllm on the host |
| API key | `netllm-local` (placeholder; real keys only for optional cloud failover) |
| Model ID | Unchanged from your current setup; must match `./netllm models` exactly |
| Backend URLs (oMLX, Ollama, LM Studio, vLLM, Strata, Basalt, FreeToken) | **`~/.config/netllm/config.toml` only** — discovery, Settings UI, or `[[routing.backends]]`. Do not keep per-machine URL lists in each client. Strata: [strata-integration.md](strata-integration.md). Basalt: [basalt-integration.md](basalt-integration.md). |
| Multi-machine swarm | Run `./netllm serve --host 0.0.0.0` on each node; clients still use **one** netllm URL. Peers merge automatically (`./netllm peers`). Optional: `./netllm gateway` on one host, then point clients at that agent only. |

**Anthropic Messages API clients** (Claude Code native path, some agents): use `http://127.0.0.1:11400` (no `/v1`) and `ANTHROPIC_API_KEY=netllm-local`.

Verify after wiring: `./netllm test --model <your-model>` (add `--api anthropic` for Messages API).

Non-standard sampling knobs (`top_k`, `min_p`, `repeat_penalty`, …) are accepted on the OpenAI-compatible routes and forwarded to backends that support them — netllm normalizes the payload for the upstream (including aliasing `repeat_penalty` to `repetition_penalty` for OpenAI-format backends such as vLLM), so tools that send Ollama/LM Studio-style options keep working through the router.

Per-tool UI steps below; Honcho-specific connector sharding: [honcho-integration.md](honcho-integration.md). Hermes Agent (CLI/TUI): [hermes-agent-integration.md](hermes-agent-integration.md). Pi: [pi-agent-integration.md](pi-agent-integration.md).

## Cursor

1. **Cursor Settings** → **Models**
2. Add OpenAI-compatible override:
   - Base URL: `http://127.0.0.1:11400/v1`
   - API key: `netllm-local`
   - Model: exact ID from `./netllm models`
3. Select that model in chat/composer
4. Verify: `./netllm test --model <your-model>`

## Claude Code

- Slash commands: `/netllm-setup`, `/netllm-connect`, `/netllm-swarm`, `/netllm-doctor`
- Project guide: [AGENTS.md](../AGENTS.md), [CLAUDE.md](../CLAUDE.md)

**OpenAI-compatible routing** (same as Cursor):

```bash
export OPENAI_BASE_URL=http://127.0.0.1:11400/v1
export OPENAI_API_KEY=netllm-local
```

**Native Anthropic Messages API** (routes to local backends via translation):

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:11400
export ANTHROPIC_API_KEY=netllm-local
```

Model ID must match `./netllm models` exactly. Verify: `./netllm test --api anthropic --model <id>`.

For cloud Anthropic failover, set a real `ANTHROPIC_API_KEY` and add an `[[routing.backends]]` with `provider = "anthropic"` in config (see [config.example.toml](../config.example.toml)).

**Known source** (optional): set `ANTHROPIC_API_KEY=netllm-claude-code` instead of `netllm-local` and add the `claude-code` block from [config.example.toml](../config.example.toml)'s `[[routing.sources]]` section — no other change. Attributes Claude Code's traffic separately in `GET /netllm/v1/status` and metrics; see [cli-source-routing-plan.md](cli-source-routing-plan.md).

## Codex

- Reads [AGENTS.md](../AGENTS.md) from repo root automatically
- Skills in `.agents/skills/` for setup and troubleshoot workflows
- **No plain env-var wiring.** Codex ignores `OPENAI_BASE_URL` for its
  built-in `openai` provider (confirmed against [openai/codex#11698](https://github.com/openai/codex/issues/11698)),
  and — as of February 2026 — every provider, including custom ones, must
  use `wire_api = "responses"`; `wire_api = "chat"` was removed entirely.
  netllm serves the Responses API at `POST /v1/responses`
  (`netllm_core.openai_responses_bridge`) specifically so Codex can reach
  it; plain Chat Completions will not work for Codex regardless of config.
- Add a **new** named provider to `~/.codex/config.toml` (the `openai` id
  is reserved and can't be redirected):

  ```toml
  model_provider = "netllm"
  model = "<model id from ./netllm models>"

  [model_providers.netllm]
  base_url = "http://127.0.0.1:11400/v1"
  env_key = "NETLLM_API_KEY"
  wire_api = "responses"
  ```

  ```bash
  export NETLLM_API_KEY=netllm-local   # or netllm-codex, see below
  ```
- **Known source** (optional): use `NETLLM_API_KEY=netllm-codex` and the
  `codex` block from [config.example.toml](../config.example.toml).
- Verify: `curl -s http://127.0.0.1:11400/v1/responses -H "Authorization: Bearer netllm-local" -H "Content-Type: application/json" -d '{"model":"<id>","input":"hi"}'`
  before pointing the real CLI at it.
- **Offline tests pass** for request/response translation and streaming event
  sequencing (`tests/test_codex_responses_bridge.py`). **Live validation**
  (curl + Codex TUI, streaming, tool calls, `source_requests` attribution) uses
  the manual checklist:
  [solutions/codex-responses-smoke.md](solutions/codex-responses-smoke.md)
  (F-39). If Codex's TUI misbehaves, check `./netllm doctor` and the agent log
  first; see [cli-source-routing-plan.md](cli-source-routing-plan.md) Phase 3.5.

## Pi ([earendil-works/pi](https://github.com/earendil-works/pi))

Full guide: [pi-agent-integration.md](pi-agent-integration.md). An extension gives Pi the router's live chat model list, so there is no list of model ids to maintain.

```bash
./netllm connect pi-agent    # prints the copy command for the extension
pi --list-models netllm
```

`~/.pi/agent/models.json` is only needed for a non-default URL or key, or to set context size, image input and thinking levels for a model.

**Known source** (optional): the extension already sends `netllm-pi-agent`; add the `pi-agent` block from [config.example.toml](../config.example.toml) or run `./netllm connect pi-agent --toggle`.

## Gemini CLI / Google Antigravity

**Gemini CLI** (`google-gemini/gemini-cli`) speaks Google's native Gemini
protocol, not an OpenAI- or Anthropic-compatible one. Custom-endpoint
support is tracked upstream but unresolved as of this writing
([google-gemini/gemini-cli#1679](https://github.com/google-gemini/gemini-cli/issues/1679),
[#16504](https://github.com/google-gemini/gemini-cli/issues/16504)) — there
is no confirmed, stable way to point it at netllm's OpenAI/Anthropic
surfaces today. Don't wire it up on the strength of a blog post claiming
otherwise; re-check those issues before trying.

**Antigravity** is the practical path instead: its Settings has a
built-in **OpenAI Compatible** custom-model option.

1. Antigravity Settings → Models → add a custom **OpenAI Compatible** model
2. Base URL: `http://127.0.0.1:11400/v1`
3. API key: `netllm-local` (or `netllm-antigravity`, see below)
4. Model: exact ID from `./netllm models`

**Known source** (optional): use API key `netllm-antigravity` and the
`antigravity` block from [config.example.toml](../config.example.toml).
Community reports note Antigravity's custom-provider support is still
maturing — verify with `./netllm test --model <id>` and a real prompt
before relying on it.

## VS Code + GitHub Copilot

When your setup supports a custom OpenAI-compatible endpoint, use the same base URL, key, and model ID. Copilot cloud models are unrelated to this path.

## Honcho

Full guide: [honcho-integration.md](honcho-integration.md). Follow **Client configuration (all tools)** above, then set Honcho-specific overrides:

```toml
# deriver / dialectic (example)
[deriver.model_config.overrides]
base_url = "http://host.docker.internal:11400/v1"
api_key = "netllm-local"
```

Connectors: single `LLM_OPENAI_COMPATIBLE_BASE_URL` (not comma-separated URLs) plus `CONNECTOR_LLM_ROUTING_STRATEGY=batch_shard` when running parallel workers. See the Honcho guide for shard headers.

## Hermes Agent (NousResearch)

Full guide: [hermes-agent-integration.md](hermes-agent-integration.md). Hermes uses **`~/.hermes/config.yaml`**, not `OPENAI_BASE_URL`, for custom endpoints.

```bash
./netllm connect hermes-agent
```

```yaml
# ~/.hermes/config.yaml
model:
  default: "<model id from ./netllm models>"
  provider: litellm
  base_url: "http://127.0.0.1:11400/v1"
  api_key: "netllm-local"

display:
  show_reasoning: true
```

Use `provider: custom` only as a fallback — it may probe endpoints netllm does not implement (blank chat). See [hermes-agent-integration.md](hermes-agent-integration.md#provider-litellm-vs-custom).

Classic CLI (`hermes chat`), TUI (`hermes --tui`), and `hermes gateway` all read the same block. TUI needs Node.js ≥ 20 (`hermes doctor`).

**Known source** (optional): use `api_key: "netllm-hermes-agent"` and the `hermes-agent` block from [config.example.toml](../config.example.toml).

## LAN / swarm gateway

```bash
./netllm peers
export OPENAI_BASE_URL=http://<gateway-ip>:11400/v1
./netllm models --url http://<gateway-ip>:11400
```

## Agent-assisted setup

In Claude Code, run `/netllm-setup` then `/netllm-connect`. In Cursor or Codex, ask to "set up netllm", the agent loads skills from `.cursor/skills/` or `.agents/skills/`.

Detailed reference: `.agents/skills/netllm-connect-editor/references/editor-settings.md`

## Embeddings

`POST /v1/embeddings` is part of the OpenAI-compatible surface — point any embeddings client (RAG pipelines, Honcho deriver, LlamaIndex, LangChain) at the same base URL. Requests route to whichever backend serves the embedding model (Ollama, oMLX, LM Studio, vLLM, or a LAN peer agent) with the same failover and spillover as chat.

```bash
curl -s http://127.0.0.1:11400/v1/embeddings \
  -H "Authorization: Bearer netllm-local" \
  -H "Content-Type: application/json" \
  -d '{"model":"nomic-embed-text:latest","input":"hello swarm"}'
```

Pick an embedding model from `GET /v1/models` — each entry carries a `capability` field (`chat`, `embedding`, `audio`, `rerank`, `other`). Chat requests against embedding/audio models are rejected with a clear `400` instead of failing upstream.

The Anthropic Messages API has no embeddings standard (Anthropic recommends third-party embedding providers), so Anthropic-wired clients use the OpenAI surface above for embeddings.

## Local-only routing

Send `X-Netllm-Local-Only: 1` on OpenAI or Anthropic requests to restrict routing to local backends only (no LAN peers, no cloud inject). Useful for privacy-sensitive prompts when the mesh also has remote peers or optional cloud failover configured.

```bash
curl -s http://127.0.0.1:11400/v1/chat/completions \
  -H "Authorization: Bearer netllm-local" \
  -H "X-Netllm-Local-Only: 1" \
  -H "Content-Type: application/json" \
  -d '{"model":"<local-model>","messages":[{"role":"user","content":"hi"}],"max_tokens":1}'
```

## Cloud failover (optional)

When no local backend serves a model, netllm can route to a cloud backend if a **real** API key is available (environment variable, config, or macOS Keychain via the menubar app). The placeholder `netllm-local` never enables cloud routing, and neither does any other token that is not the vendor's own (see [What a client's key can do](#what-a-clients-key-can-do)).

**Pre-configured providers** — Moonshot AI (Kimi), Z.ai (GLM), OpenAI, Anthropic, OpenRouter, and Alibaba Cloud DashScope (Qwen) each have a base URL, model catalog, and auth mode built in (see [config.example.toml](../config.example.toml) `[cloud]` section for the full reference):

```bash
netllm cloud list                       # all pre-configured providers + enabled/key state
netllm cloud enable moonshot            # enable one
netllm cloud set-key moonshot           # prompt for a key (hidden input)
netllm cloud set-key moonshot --env MOONSHOT_API_KEY   # reference an env var instead
netllm cloud fallback local             # cloud tried first, local mesh as fallback
netllm cloud test moonshot              # probe reachability + model catalog
netllm cloud connect openrouter         # OAuth PKCE sign-in (browser) — OpenRouter only
```

On macOS, the same controls live in **Settings → Cloud** (keys stored in Keychain) and the `/ui/` dashboard's **Cloud** tab.

- **Master switch**: `cloud.enabled = false` disables all cloud routing regardless of keys or policies.
- **Fallback direction**: `cloud.fallback` = `"cloud"` (default: local first, cloud as last resort), `"local"` (cloud first, local as fallback), or `"none"` (no automatic fallback — only reachable via an explicit `allow_cloud` routing policy or `x-netllm-backend` pin).
- Explicit `[[routing.backends]]` rows still work unchanged. So does the older route that uses an `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` from the agent's environment, or a key the client sends, without a `[cloud.providers.*]` entry.
- **Switching a provider off**: `[cloud.providers.openai]` or `[cloud.providers.anthropic]` with `enabled = false` also closes that older route for the vendor, whoever supplies the key. With no such entry the route stays available.

### What a client's key can do

A key sent by a client (`Authorization: Bearer …` on the OpenAI endpoints, `x-api-key` on `/v1/messages`) is forwarded to a cloud vendor only when it is that vendor's: `sk-…` goes to OpenAI and `sk-ant-…` to Anthropic. Anthropic and OpenRouter (`sk-or-…`) keys are never sent to OpenAI. The same check applies to the two environment variables.

The `swarm.cluster_token`, source keys and secrets, and any key this agent holds for a local engine or another provider are never forwarded, whatever they look like. Such a token is ignored for cloud purposes: the request uses local backends and configured providers, and a model nobody serves is answered by netllm itself with a "not found" error (on `/v1/messages`, a 401 asking for an Anthropic key while that route is open).

Some placeholder keys from other tools also start with `sk-`. netllm cannot tell those from a real OpenAI key, so use `netllm-local` as the placeholder, or switch the provider off.

Cloud paths are opt-in; default mesh behavior remains local-first.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| Agent unreachable | `./netllm serve` (source) or `netllm start` (packaged install) |
| No models | Start Ollama/LM Studio/vLLM (oMLX on macOS); `./netllm discover` |
| Editor errors on model | Model string must match `./netllm models` exactly |
| Full diagnostic | `./netllm doctor` or `/netllm-doctor` |

Platform-specific guides: [macos-troubleshooting.md](macos-troubleshooting.md) · [linux-troubleshooting.md](linux-troubleshooting.md) · [windows-troubleshooting.md](windows-troubleshooting.md)
