# Basalt (local provider)

[Basalt](https://github.com/jesdga) is a local inference runtime for `.basalt` model packs with OpenAI + Anthropic compatible APIs. The default port is **8080** (`--port` / `BASALT_PORT`); this host runs it on **:1920** via `basalt.service`.

netllm discovers Basalt like other local providers when `basalt` is listed under `[discovery].providers`. The spec is **Linux-only** (the registry's `platforms` field), so `netllm init` on macOS never enables the scanner.

## Endpoints (Basalt root, not `/v1` alone)

| Purpose | Method / path |
|---------|----------------|
| OpenAI chat | `POST /v1/chat/completions` |
| Anthropic messages | `POST /v1/messages` |
| Models / catalog | `GET /v1/models` |
| Load state + identity | `GET /health` (`loaded` boolean, `service: "basalt"`) |
| Live metrics | `GET /metrics` (JSON: `live`, `totals`, `best`, `engine`) |

`/health` is the identity fingerprint: Basalt's carries `service: "basalt"`, which nothing else sets. Strata's `/health` also has a `loaded` key, so the discovery classifier probes Basalt **before** Strata on shared ports (see `netllm_discovery.local._classify_provider_at_url`).

## Environment

| Variable | Role |
|----------|------|
| `BASALT_PORT` | Comma-separated ports to scan (registry `port_env`) |
| `BASALT_API_KEY` | Bearer token when Basalt is started with `--api-key` |

Per-URL keys can be stored in `[[routing.backends]]` like other providers.

## This host

- Pack: `Qwen4-35B-A3B-MXFP8.basalt` (57.5 GiB, MXFP8 experts + Q8_0 dense, KLD 0.0390).
- Config: `/mnt/nvme-models/basalt/configs/basalt-qwen4-mxfp8.json` (int8 KV, ctx 262144, DFlash2 drafter spec 8, max-running 8, vision dynamic, prompt + conversation caches).
- Unit: `~/.config/systemd/user/basalt.service` → `/mnt/nvme-models/basalt/scripts/basalt-serve.sh`.
- netllm: `[discovery.provider_urls].basalt = ["http://127.0.0.1:1920/v1"]`, backend row `b-basalt-1920` with `provider = "basalt"`, and the model id in the `qwen4-35b` pool + alias.
- Dashboard: engine `basalt` + GPU mode `basalt` (Basalt + lazy Strata on :8095) in `/mnt/nvme-models/strata-eval/dashboard/server.py`.

## Coexistence with Strata / oMLX

All three can default to `:8080`. Identity order in the classifier: Basalt (`service` field) → Strata (`loaded` key) → oMLX (admin probe). A pinned `provider_urls` entry always wins over the scan order.
