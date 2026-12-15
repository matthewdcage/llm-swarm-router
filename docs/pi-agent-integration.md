# Pi integration guide

Use **netllm** as a model provider in [Pi](https://github.com/earendil-works/pi), with a model list that follows the router. A small Pi extension reads `GET /v1/models`, so a model you add to or remove from the mesh shows up in Pi without editing a file.

## Install

```bash
./netllm connect pi-agent
```

It checks the agent and prints a copy command for the extension. netllm never edits Pi's files, so run the command yourself, then start Pi (or `/reload` in a running session):

```bash
pi --list-models netllm
```

On a machine without netllm, copy [netllm.js](../packages/netllm-cli/src/netllm_cli/harness_files/pi/netllm.js) to `~/.pi/agent/extensions/` and set the router's URL as shown below.

Copy the file again after upgrading netllm to pick up changes to the extension.

## Make `netllm/auto` the default

`netllm/auto` picks a real model for you, and Pi's footer shows which one answered. Set it in `~/.pi/agent/settings.json`, with the models you prefer in order:

```json
{
  "defaultProvider": "netllm",
  "defaultModel": "auto",
  "netllmAuto": ["<model id from ./netllm models>"]
}
```

1. A session starts on the first `netllmAuto` model the router lists.
2. Otherwise it uses what is running on the router's machine, then what is running on another node. Without `netllmAuto`, this comes first.
3. It stays on that model, so the engine does not have to read the whole conversation again. It moves on only when a request fails or the router stops listing the model. A new session starts from step 1.

`auto` only ever picks `netllm` models. If none can answer, you get an error.

**A normal model as the default is riskier.** If the router does not list it when Pi starts, Pi switches to another provider, which can be a **cloud** one if Pi has a key for it. This includes names the router answers through a model pool but does not list.

## What you get

- **Chat models only.** Embedding, audio, rerank and converter models are left out, using the `capability` field in `/v1/models`.
- **Refresh.** The list is fetched when Pi starts and each time you open `/model`.
- **Router down.** Pi starts with the last list it saw, kept in `~/.pi/agent/netllm-models.json`. Before any list has been seen it uses your hand-written entries. Opening `/model` then shows `Could not refresh netllm; showing cached models.`

## URL and key

The defaults are `http://127.0.0.1:11400/v1` and the key `netllm-pi-agent`. To change either, merge this into `~/.pi/agent/models.json`:

```json
{
  "providers": {
    "netllm": {
      "api": "openai-completions",
      "baseUrl": "http://<gateway-ip>:11400/v1",
      "apiKey": "netllm-pi-agent"
    }
  }
}
```

If the router sets `swarm.require_token_for_inference`, other machines must send the cluster token as the key. Use `"apiKey": "$NETLLM_API_KEY"` to keep it out of the file.

`netllm-pi-agent` lets the router count Pi's traffic separately once the source is registered: `./netllm connect pi-agent --toggle`.

## Context size, images and thinking

`/v1/models` does not report these, so a model with no entry gets cautious settings: text only, no thinking levels, 128,000 tokens of context and 8,192 of output. The 128,000 is Pi's own default, not a measured value. Lower it for a model with a smaller window.

Describe a model under `providers.netllm.models`. The provider must also have `"api": "openai-completions"`, or Pi rejects the whole block:

```json
{
  "id": "<model id from ./netllm models>",
  "contextWindow": 262144,
  "maxTokens": 16384,
  "input": ["text", "image"],
  "reasoning": true,
  "compat": { "supportsReasoningEffort": true }
}
```

- An entry only describes a model. If the router is not serving that id, Pi does not list it.
- Ids match without regard to case, as in the router. An exact match wins.
- Pi's `modelOverrides` work too, and are applied last.
- An alias and the model behind it are separate ids, so describe each one you use.

## Requirements

Refreshing needs Pi 0.80.8 or newer, and `netllm/auto` needs 0.99.0. The extension was tested on Pi 1.10.0.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| A model is missing | `./netllm models` shows its capability. Only `chat` models are listed in Pi |
| `Could not refresh netllm` | `./netllm doctor`, then check `baseUrl` in `~/.pi/agent/models.json` |
| Your default model is gone at startup | The router does not list it now, so Pi starts on another model, possibly a cloud one. [Use `netllm/auto`](#make-netllmauto-the-default) |
| `netllm/auto` says nothing is running | Start a model, or add one to `netllmAuto`. `auto` does not load a model you have not named |
| `no "api" specified` | Add `"api": "openai-completions"` to the `netllm` block in `~/.pi/agent/models.json` |
| The list differs from `pi --list-models netllm` in a clean config | Another extension in `~/.pi/agent/extensions/` also registers `netllm`. Keep one |
| `PI_OFFLINE` is set | Pi does no refreshes, so the last known list is used |
