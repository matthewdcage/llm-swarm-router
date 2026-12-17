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
// `netllm/auto` is a model that is always there, so it is safe as Pi's default:
// see autoModel() below. `netllmAuto` in settings.json lists what it prefers.
//
// Plain JavaScript with no imports from Pi, so one file works across Pi
// versions and runs under bare node in tests/test_pi_extension.py.
// `refreshModels` needs Pi 0.80.8 or newer; older versions only get the list
// fetched at startup, and `auto` needs 0.99.0.

import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const PROVIDER_ID = "netllm";
const AUTO_ID = "auto";
// Engines whose model list includes what is only on disk. The others (vLLM,
// SGLang, FreeToken, ...) list the model they are running.
const CATALOG_ENGINES = ["ollama", "lmstudio", "omlx"];
const THINKING_LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];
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

// Models `auto` tries first, in order. settings.json allows extra keys and Pi
// keeps them when it saves; models.json has a fixed schema.
function autoPreferences() {
  try {
    const wanted = parseJsonc(readFileSync(join(agentDir(), "settings.json"), "utf8")).netllmAuto;
    return [wanted ?? []].flat().filter((id) => typeof id === "string");
  } catch {
    return [];
  }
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
function chatModels(payload) {
  if (!Array.isArray(payload?.data)) throw new Error("netllm: unexpected /v1/models response");
  const usableId = (id) =>
    typeof id === "string" && id !== "" && !/[\u0000-\u001f\u007f-\u009f]/.test(id);
  return payload.data.filter((row) => (row?.capability ?? "chat") === "chat" && usableId(row?.id));
}

async function getJson(url, apiKey, signal) {
  const response = await fetch(url, {
    headers: apiKey ? { Authorization: `Bearer ${apiKey}` } : {},
    signal,
  });
  if (!response.ok) {
    throw new Error(`netllm: GET ${new URL(url).pathname} returned HTTP ${response.status}`);
  }
  return response.json();
}

async function fetchCatalog(baseUrl, apiKey, signal) {
  const rows = chatModels(await getJson(`${baseUrl}/models`, apiKey, signal));
  const ids = [...new Set(rows.map((row) => row.id))];
  // A router that has just started lists nothing until its first scan. Failing
  // keeps the last known list instead of emptying the picker.
  if (ids.length === 0) throw new Error("netllm: the router lists no chat models");
  const served = rows.filter((row) => row.scope === "local" && !CATALOG_ENGINES.includes(row.owned_by));
  return { baseUrl, ids, served: served.map((row) => row.id) };
}

// What is running now, the router's own machine first. /v1/models also lists
// models that are only on disk, so it is not enough. Nor is model-state: the
// router cannot ask every engine what is loaded, so `served` fills that gap.
async function fetchRunning({ baseUrl, served }, apiKey, signal) {
  let rows = [];
  try {
    const url = `${baseUrl.replace(/\/v1$/, "")}/netllm/v1/model-state`;
    rows = (await getJson(url, apiKey, signal)).rows;
  } catch {
    // An older router, or one that does not let this machine read its state.
  }
  const names = (loaded, local) =>
    rows.filter((row) => row.loaded === loaded && (row.scope === "local") === local).map((row) => row.model);
  const idle = names(false, true);
  return [...names(true, true), ...served.filter((id) => !idle.includes(id)), ...names(true, false)];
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
    // `auto` is ours: Pi refuses a virtual model whose id a real one has.
    return ids.filter((id) => id !== AUTO_ID).map((id) => describe(id, config));
  };
  const update = async (config, apiKey, signal) => {
    live = await fetchCatalog(config.baseUrl, apiKey, signal);
    writeCache(config.baseUrl, live.ids);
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

  const providerConfig = (config, models) => ({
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
  pi.registerProvider(PROVIDER_ID, providerConfig(config, knownModels(config)));

  // `auto` uses the first preferred model the router lists, else whatever is
  // running. It then stays on that model, because moving a conversation makes
  // the next engine read all of it again. It moves on when the model leaves the
  // list or a request to it fails: being listed, or even reported as loaded,
  // does not mean an engine accepts it (a Mac short of memory answers 507).
  // Only netllm models are ever chosen. With none, the request ends in an error
  // rather than on some other provider.
  const autoModel = {
    provider: PROVIDER_ID,
    id: AUTO_ID,
    name: "Auto (preferred model, else what is running)",
    thinkingLevels: THINKING_LEVELS,
    async route(request, ctx) {
      const config = readConfig();
      const key = startupKey(config.apiKey ?? DEFAULT_API_KEY);
      const before = knownModels(config).map((model) => model.id);
      let ids = before;
      let problem = "no preferred model is listed and nothing is running";
      // Tool follow-ups stay put, so only a new message or a failure looks again.
      if (request.reason === "user" || request.reason === "retry") {
        try {
          await update(config, key, AbortSignal.timeout(STARTUP_TIMEOUT_MS));
          const models = knownModels(config);
          ids = models.map((model) => model.id);
          // The model about to be chosen must be in Pi's catalog.
          if (ids.join("\n") !== before.join("\n")) {
            pi.registerProvider(PROVIDER_ID, providerConfig(config, models));
          }
        } catch (error) {
          // Carry on with the known list: the router may be back for the request.
          problem = `cannot read the model list from ${config.baseUrl} (${error.message})`;
        }
      }

      // `direct` requests (compaction) carry no state, but do say what answered last.
      const previous = request.previous?.model;
      const current =
        request.state?.model ?? (previous?.provider === PROVIDER_ID ? previous.id : undefined);
      const failed = request.reason === "retry" ? [...(request.state?.failed ?? [])] : [];
      if (request.failed?.model.provider === PROVIDER_ID) failed.push(request.failed.model.id);

      const usable = (id) => ids.includes(id) && !failed.includes(id);
      let chosen = usable(current) ? current : undefined;
      if (chosen === undefined) {
        const listed = (name) =>
          ids.find((id) => id === name) ?? ids.find((id) => id.toLowerCase() === name.toLowerCase());
        const known = live?.baseUrl === config.baseUrl ? live : { baseUrl: config.baseUrl, served: [] };
        const running = await fetchRunning(known, key, AbortSignal.timeout(STARTUP_TIMEOUT_MS));
        const candidates = [...autoPreferences(), ...running].map(listed).filter((id) => id !== undefined);
        // Once everything has failed, start over: the first may have recovered.
        chosen = candidates.find(usable) ?? candidates[0];
        if (!candidates.some(usable)) failed.length = 0;
      }
      if (chosen === undefined) {
        throw new Error(`netllm: ${problem}. Run ./netllm doctor`);
      }
      const unchanged =
        request.state?.model === chosen && (request.state.failed ?? []).join("\n") === failed.join("\n");
      return {
        model: ctx.modelRegistry.find(PROVIDER_ID, chosen),
        thinkingLevel: request.thinkingLevel,
        // Pi stores every new object in the session, so return one only on a change.
        ...(!unchanged && { state: { model: chosen, failed } }),
      };
    },
  };
  // Not in Pi before 0.99.0.
  pi.registerVirtualModel?.(autoModel);
}
