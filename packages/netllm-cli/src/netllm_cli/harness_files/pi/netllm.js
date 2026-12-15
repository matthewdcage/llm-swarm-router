// netllm provider for the Pi coding agent (https://github.com/earendil-works/pi).
//
// Pi's `netllm` model list comes from the router's live GET /v1/models instead
// of a hand-written list. Copy this file to ~/.pi/agent/extensions/netllm.js;
// `./netllm connect pi-agent` prints the command.
//
// ~/.pi/agent/models.json is optional and only ever read:
//   - providers.netllm.baseUrl / apiKey / compat configure the connection.
//   - providers.netllm.models[] and modelOverrides describe models. The router
//     does not report context size, image input or thinking levels, so an entry
//     here supplies them when its id is in the live list. It does not add a
//     model the router is not serving.
//
// When the router cannot be reached Pi keeps the last list it saw (cached in
// netllm-models.json beside models.json), or the hand-written one before that.
//
// Plain JavaScript with no imports from Pi, so one file works across Pi
// versions and runs under bare node in tests/test_pi_extension.py.
// `refreshModels` needs Pi 0.80.8 or newer; older versions only get the list
// fetched at startup.

import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const PROVIDER_ID = "netllm";
const DEFAULT_BASE_URL = "http://127.0.0.1:11400/v1";
const DEFAULT_API_KEY = "netllm-pi-agent";
// Startup waits for this, so an unreachable LAN gateway must not hold Pi up.
const STARTUP_TIMEOUT_MS = 2_000;
const REFRESH_TIMEOUT_MS = 10_000;

// For models nobody has described. The limits are a guess: 128000 is Pi's own
// default. Image input and thinking stay off until an entry says otherwise.
const DEFAULT_MODEL = {
  reasoning: false,
  input: ["text"],
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  contextWindow: 128_000,
  maxTokens: 8_192,
};
// Local engines behind the router take `max_tokens` and the `system` role.
const DEFAULT_COMPAT = {
  maxTokensField: "max_tokens",
  supportsDeveloperRole: false,
  supportsStore: false,
};

// Read on every call, not once: --agent-dir sets the variable after startup.
function agentDir() {
  const dir = process.env.PI_CODING_AGENT_DIR;
  if (!dir) return join(homedir(), ".pi", "agent");
  return dir === "~" || dir.startsWith("~/") ? join(homedir(), dir.slice(1)) : dir;
}

function cachePath() {
  return join(agentDir(), "netllm-models.json");
}

// Pi accepts `//` comments and trailing commas in models.json, so do the same.
function parseJsonc(text) {
  const STRING = String.raw`"(?:\\.|[^"\\])*"`;
  return JSON.parse(
    text
      .replace(/^﻿/, "")
      .replace(new RegExp(String.raw`${STRING}|//[^\n]*`, "g"), (m) => (m[0] === '"' ? m : ""))
      .replace(new RegExp(String.raw`${STRING}|,(\s*[}\]])`, "g"), (m, tail) => tail ?? m),
  );
}

// A missing or broken models.json means "no overrides". Pi reports a broken
// file itself, so there is nothing to add here.
function readConfig() {
  let provider;
  try {
    provider = parseJsonc(readFileSync(join(agentDir(), "models.json"), "utf8"))?.providers?.[PROVIDER_ID];
  } catch {}
  const models = Array.isArray(provider?.models) ? provider.models : [];
  return {
    api: provider?.api ?? "openai-completions",
    apiKey: provider?.apiKey,
    baseUrl: (provider?.baseUrl ?? DEFAULT_BASE_URL).replace(/\/+$/, ""),
    compat: provider?.compat,
    models: models.filter((model) => typeof model?.id === "string"),
  };
}

// Only literal and $NAME keys are resolved here. Pi resolves the rest (shell
// commands, /login) and hands the result to refreshModels.
function startupKey(apiKey) {
  if (typeof apiKey !== "string" || apiKey.startsWith("!")) return undefined;
  const name = /^\$(?:(\w+)|\{(\w+)\})$/.exec(apiKey);
  if (name) return process.env[name[1] ?? name[2]];
  return apiKey.includes("$") ? undefined : apiKey;
}

// `capability` is absent on older routers, which is not a reason to hide a
// model. Ids come from LAN peers and are drawn in a terminal, so one carrying
// control characters is dropped.
function chatModelIds(payload) {
  if (!Array.isArray(payload?.data)) throw new Error("netllm: unexpected /v1/models response");
  const ids = payload.data
    .filter((row) => (row?.capability ?? "chat") === "chat")
    .map((row) => row?.id)
    .filter((id) => typeof id === "string" && id !== "" && !/[\u0000-\u001f\u007f-\u009f]/.test(id));
  return [...new Set(ids)];
}

async function fetchIds(baseUrl, apiKey, signal) {
  const response = await fetch(`${baseUrl}/models`, {
    headers: apiKey ? { Authorization: `Bearer ${apiKey}` } : {},
    signal,
  });
  if (!response.ok) throw new Error(`netllm: GET /v1/models returned HTTP ${response.status}`);
  const ids = chatModelIds(await response.json());
  // A router that has just started lists nothing until its first scan. Failing
  // keeps the last known list instead of emptying the picker.
  if (ids.length === 0) throw new Error("netllm: the router lists no chat models");
  return ids;
}

// The cache belongs to one router: a list from another baseUrl is not "last known".
function readCache(baseUrl) {
  try {
    const cache = JSON.parse(readFileSync(cachePath(), "utf8"));
    if (cache.baseUrl === baseUrl && Array.isArray(cache.ids) && cache.ids.length > 0) {
      return cache.ids.filter((id) => typeof id === "string");
    }
  } catch {}
  return undefined;
}

// Written beside and renamed, because several Pi processes share the file.
// Losing the cache only costs the offline list, so a read-only dir is fine.
function writeCache(baseUrl, ids) {
  const path = cachePath();
  const temp = `${path}.${process.pid}.tmp`;
  try {
    mkdirSync(agentDir(), { recursive: true });
    writeFileSync(temp, `${JSON.stringify({ baseUrl, ids }, null, 2)}\n`);
    renameSync(temp, path);
  } catch {}
}

// The router matches model names without regard to case, so a hand-written
// entry applies across case too. Only an exact match lends its display name:
// the router can list `Foo` and `foo`, and both must stay tellable apart.
function describe(id, config) {
  const exact = config.models.find((model) => model.id === id);
  const entry =
    exact ?? config.models.find((model) => model.id.toLowerCase() === id.toLowerCase()) ?? {};
  return {
    ...DEFAULT_MODEL,
    ...entry,
    id,
    name: exact?.name ?? id,
    api: entry.api ?? config.api,
    baseUrl: entry.baseUrl ?? config.baseUrl,
    compat: { ...DEFAULT_COMPAT, ...config.compat, ...entry.compat },
  };
}

/** @param {import("@earendil-works/pi-coding-agent").ExtensionAPI} pi */
export default async function (pi) {
  // `live` is what this process last fetched, kept with the router it came from.
  let live;

  const knownModels = (config) => {
    const ids =
      (live?.baseUrl === config.baseUrl ? live.ids : undefined) ??
      readCache(config.baseUrl) ??
      config.models.map((model) => model.id);
    return ids.map((id) => describe(id, config));
  };
  const update = async (config, apiKey, signal) => {
    const ids = await fetchIds(config.baseUrl, apiKey, signal);
    live = { baseUrl: config.baseUrl, ids };
    writeCache(config.baseUrl, ids);
  };

  const config = readConfig();
  // Pi skips catalog refreshes when PI_OFFLINE is set, so skip this one too.
  if (process.env.PI_OFFLINE === undefined) {
    try {
      await update(
        config,
        startupKey(config.apiKey ?? DEFAULT_API_KEY),
        AbortSignal.timeout(STARTUP_TIMEOUT_MS),
      );
    } catch {
      // Router down or slow: start with the known list. /model retries and says so.
    }
  }

  const models = knownModels(config);
  pi.registerProvider(PROVIDER_ID, {
    name: "netllm",
    api: config.api,
    baseUrl: config.baseUrl,
    // An extension key would win over the one in models.json, so only fill a gap.
    ...(config.apiKey === undefined && { apiKey: DEFAULT_API_KEY }),
    ...(models.length > 0 && { models }),
    // Pi calls this twice per refresh: first with allowNetwork false to restore
    // the known list, then for real. A throw leaves the restored list in place
    // and shows "Could not refresh netllm; showing cached models." in /model.
    async refreshModels({ allowNetwork, credential, signal }) {
      const current = readConfig();
      if (allowNetwork) {
        const timeout = AbortSignal.timeout(REFRESH_TIMEOUT_MS);
        await update(
          current,
          credential?.type === "api_key" ? credential.key : undefined,
          signal ? AbortSignal.any([signal, timeout]) : timeout,
        );
      }
      return knownModels(current);
    },
  });
}
