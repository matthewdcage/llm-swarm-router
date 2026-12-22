# 02: Live evidence from config history and the running mesh

Investigator slice: what this machine's real config history and the live mesh show.
Snapshot taken 2026-12-22, about 12:15 AEST, on the gateway `matthew-MS-7E59` (agent `27746295`, netllm 0.5.4.1, systemd, up since 06:11).
Everything here was read-only. No config was edited and nothing was restarted. Secrets are shown as `<redacted>`.

Sources:
- `~/.config/netllm/config.toml` and its 54 backups
- `~/.config/netllm/stats.json`
- `~/.local/state/netllm/profiles.json`
- GETs to `/netllm/v1/{status,model-state,peers,doctor,telemetry,config/schema,logs}` and `/v1/models`
- `./netllm doctor`, `./netllm status --models`, `./netllm models`
- `journalctl --user -u netllm` (kept since 2026-12-10)
- `/mnt/nvme-models/strata-eval/results/`
- repo-root `strata-4090-benchmark-*`

## Summary

- **The config has 55 versions in 4.5 months, and 31 of them came in the last 13 days (Dec 9 to Dec 21).** Agent sessions take the backups by hand with `cp -p`, so each file keeps the mtime of the content it saved. Each label names the change that was about to be made. Nothing in the product keeps config history or offers undo. Only `bak-v1` and `bak-v2` were written by netllm (migration backups).
- **Most of the churn is model-to-name mapping, not routing policy.** 25 of 54 changes touched `model_aliases` and 21 touched pool `models`. 19 touched backend rows being enabled, disabled, added or removed. The alias `qwen3.8-flash-next-uncensored` changed in 10 versions and the pool `flash-local` in 13.
- **The user hand-builds fallback chains inside aliases, then undoes them.** Other model families were appended to the Flash alias 4 times: Qwen4 dealign (T24), DeepSeek-1214 (T43), Qwen4 oQ4e (T44) and Qwen4 Basalt (T46). Two of those were reverted within days (T28, T49). The router has no "fallback" concept, so an alias does the job.
- **Several settings went in a full circle.** `default_strategy` changed 4 times and ended where it began (`local_spillover`). `spillover_max_local_in_flight` went 12, 2, 8, 32, 8. The Honcho sources' `prefer_provider` went freetoken, custom, freetoken, strata, freetoken. `max_backend_failures` went 10, 20, 3. These are thresholds and preferences the router could measure for itself.
- **The current config mostly points at things that do not exist.** Only 9 of the 45 model names in aliases and pools are served by any online node. 5 of the 9 enabled backends refuse connections (:8095, :8099, :8017, :8096, :8142). The `qwen4-35b` pool can do nothing: its only live model is on the Macs, and its hosts list holds only the gateway. Doctor reports "4 of 9 enabled backends healthy" with `ok: true`.
- **The pool can swap in a different model family without anyone seeing it.** `flash-local` has one live member, `Mistral-5-Nano-Preview` on basalt :1920. Today's counters add up to about 280 Flash-named and about 310 `qwen4-35b` requests that the basalt engine served. Telemetry keys traffic by the *requested* model only, so the served model of a request cannot be checked.
- **Data for a model leaderboard is already on disk, but in pieces.**
  - 13 bench rows (`profiles.json`)
  - 19 strata-eval runs with quality and API suites (811 result lines)
  - per-backend failure counts in journald
  - 24 hours of per-model traffic in memory

  Nothing joins them. The live passive speed measurements (EWMA) are lost on every restart. The repo-root `strata-4090-benchmark-*` files are a byte-identical copy of one strata-eval run, and no code reads them.

## Config change timeline

How to read it:
- **Date** is the mtime of the resulting version, so it shows when the change was written.
- **Label** is the label on the pre-change backup.
- **T01 and T02** are netllm's own migration backups.
- Two pairs share a minute: T12/T13 and T39/T40. Their order comes from the second.

| # | Date | Label | Areas | What changed | Inferred intent |
|---|------|-------|-------|--------------|-----------------|
| T01 | 08-11 07:05 | `v1` (auto migration) | agent, discovery, backends, pools, schema | role peer→**gateway**; ollama discovered; :8000 vLLM row dropped; :8013 max_concurrency 0→32; `pool`/`pool-2` hosts filled with backend UUIDs and `peer:` ids; schema →2 | Become the gateway; first pools |
| T02 | 08-11 14:53 | `v2` (auto migration) | backends, discovery, schema | :8013 row gets `row_id`; :8000 added to `ignored_urls`; schema →3 | Migration; stop rediscovering a dead engine |
| T03 | 08-21 15:36 | `prepoolfix` | pools, aliases, backends, capacity, swarm | pool hosts reworked (UUIDs, base URLs, peers); :8013 row replaced by `b-nemotron-8015`; alias `gemma-4-e4b-it-8bit`→nemotron and `qwen3.6-35b` qwen3:32b→nemotron (**cross-family**); spillover 12→2; `max_in_flight_per_backend` 0→8; agent max_concurrency 0→6; cluster token set (`<redacted>`) | Make pool overflow land on nemotron |
| T04 | 08-24 09:00 | `swarm-pool` | sources, pools, strategy, thresholds, discovery, aliases | freetoken discovered; 4 sources created (hermes-agent, deepseek, buzz, honcho), 3 with `prefer_provider=freetoken`; family pools `gemma-nvfp4`, `nemotron`, `qwen` created and old `pool` disabled; `mesh_coordinator=gateway`; `follow_gateway_capacity=true`; `max_backend_failures` 10→20; agent max_concurrency 6→56; spillover 2→8 | Pool by model family across the swarm; tag traffic by harness |
| T05 | 09-08 19:03 | `openbot` | backends, strategy, pools, sources, capacity | row `b-freetoken-gemma` (:1919) added; nemotron row **disabled**; strategy local_spillover→**local_first**; `gemma-nvfp4` pool disabled; honcho source enabled and set local_only; spillover 8→32 | Replace nemotron with freetoken |
| T06 | 10-07 16:25 | `20260911` | discovery, swarm | omlx dropped from Linux discovery; `ignored_urls` cleared; static peer `100.72.59.239` added (the Mac mini's VPN address) | Clean-up; reach the Mac over VPN |
| T07 | 10-08 08:58 | `pre-freetoken-fix` | backends, sources | freetoken row and 3 sources: provider/prefer freetoken→**custom** | Work around a freetoken provider bug |
| T08 | 10-08 11:17 | `pre-freetoken-restore` | backends, sources | reverts T07 (custom→freetoken) | Code fixed, so the workaround is undone |
| T09 | 10-14 17:29 | `pre-honcho-bg` | sources, discovery | new source `honcho-bg` (local_only, prefer freetoken); strata discovery URL :8095 | Split Honcho background load; add strata |
| T10 | 10-15 06:51 | `pre-strata` | backends | row `b-strata-8095` (max 8) | Cap strata concurrency |
| T11 | 10-19 19:59 | `pre-pi-alias` | aliases, pools, sources, routing | alias `qwen3.8-flash-next-uncensored` created; `qwen` pool emptied of 27B; honcho/honcho-bg prefer freetoken→**strata**; `strata_auto_load`; `overlay_discovery` | Flash becomes the default model; Honcho moves to strata |
| T12 | 10-19 21:30 | `20261019-195931` | policies | policies `flash-next-uncensored-spread` and `…-alias-spread` (least_load), **one per letter case** | Spread Flash load; needs two rows because `model_prefix` is case-sensitive (`routing_policy.py:53`) |
| T13 | 10-19 21:30 | `allowcloud` | policies | `allow_cloud=true` on both | Let Flash fall back to cloud |
| T14 | 10-20 13:40 | `pre-freetoken-row` | backend toggle | freetoken row **disabled** | Engine retired or broken |
| T15 | 11-10 13:47 | `20261110` | backends, aliases | remote row `b-strata-4090` (100.72.166.250:8095, local=false, max 2, key `<redacted>`); alias `…-4090`, also appended to the Flash alias | Register a non-netllm RTX 4090 host by hand |
| T16 | 11-10 14:15 | `20261110b` | backend toggle, aliases | freetoken row **re-enabled**; `qwen3.6` aliases gain 3 targets; `qwen3.8-27b` +MTP; `qwen3.8-27b-uncensored` created | Flip-flop on freetoken (T14); alias new quants |
| T17 | 11-11 20:53 | `20261110c` | aliases | Flash alias + FT022, +MTP | Add new quants as fallbacks |
| T18 | 11-11 20:53 | `prefer-freetoken` | sources | buzz and deepseek drop `prefer_provider=freetoken` | Stop steering harnesses to freetoken |
| T19 | 11-24 19:00 | `dsv41` | backends, aliases, pools | row `b-strata-dsv41` (:8096, max **1**); alias `deepseek-v4.1-flash`; pool `flash-local` created (hosts given by URL :8095, :8096) | New model DeepSeek V4.1 Flash, pooled with Flash |
| T20 | 11-30 14:51 | `qwen27pi` | backends, aliases | row `b-qwen27pi-8017` and alias | New fine-tune |
| T21 | 12-04 10:38 | `mimo` | backends, aliases | row `b-mimo-8018` and alias | New model |
| T22 | 12-04 12:26 | `20261204` | backends, aliases | row `b-inkling-8130`, 2 inkling aliases, `deepseek-v4.1-flash-uncensored` | New model |
| T23 | 12-05 19:08 | `20261204b` | aliases | `deepseek-v4.1-flash` and `-uncensored` made **mutual fallbacks** | Fallback chain via alias |
| T24 | 12-05 19:48 | `qwen4` | aliases, pools | Qwen4-35B dealign: 2 aliases; **appended to both Flash aliases** (cross-family); `flash-local` +:1919 host, +MTP, +dealign | Use the new Qwen4 as a Flash fallback |
| T25 | 12-06 15:46 | `cohost` | strategy, pools, policies, sources, capacity, swarm | local_first→**local_spillover**; `flash-local` hosts **+both Macs**; oQ4e into `flash-local` and old `pool` (re-enabled); Flash policies `prefer_provider=strata`; honcho sources strata→**freetoken**; spillover 32→8; static peers 10.0.0.18 and 10.0.0.32 | Co-host Qwen4 on the Macs; spill Flash to them |
| T26 | 12-09 10:00 | `20261209-095528` | aliases, pools, backends, strategy | **big clean-up:** 7 dead aliases removed (inkling ×2, mimo, nemotron, qwen3.8-27b-pi, gemma4:26b, gemma MLX-6bit); 4 pools removed (`pool`, `pool-2`, `qwen`, `nemotron`); 4090 row deleted; alias `qwen4-35b` and pool `bge-m3` added; pool hosts rewritten from URLs to agent id `27746295`; strategy →**least_load**; `mesh_coordinator` gateway→off; `follow_gateway_capacity` off | Prune dead references by hand |
| T27 | 12-09 10:10 | `20261209-101016` | pools | Qwen4 models moved out of `flash-local` into a new `qwen4-35b` pool | Separate the families |
| T28 | 12-09 10:11 | `20261209-101142` | aliases | dealign **removed** from both Flash aliases | Revert T24 |
| T29 | 12-09 10:24 | `20261209-102414` | backend toggles | **5 rows disabled**: freetoken, inkling, mimo, qwen27pi, strata-dsv41 | Dim offline engines without deleting them |
| T30 | 12-09 10:39 | `maxfail` | thresholds | `max_backend_failures` 20→**3** | Fail fast off dead engines |
| T31 | 12-09 12:05 | `eta` | scoring | `scoring = "eta"` | Use measured speed for scoring |
| T32 | 12-11 10:47 | `qwen4pi` | aliases | `qwen4-35b-pi`, `qwen4-35b-a3b-pi` | New fine-tune |
| T33 | 12-11 11:23 | `27bpi-pool` | discovery, pools | :8017 into vllm `provider_urls`; `qwen3.8-27b-pi` into the **qwen4-35b** pool (cross-family) | Put the 27B fine-tune in the Qwen4 pool |
| T34 | 12-14 12:08 | `penny` | backends, discovery, policies | row `b-penny-8099`; :8099 in `provider_urls`; Flash policies prefer strata→**vllm** | New vLLM Flash engine |
| T35 | 12-14 13:29 | `dimmed` | backend toggle | `b-qwen27pi-8017` **re-enabled** (port now runs a different model) | Reuse a port for a "dimmed" model |
| T36 | 12-14 15:16 | `qwen4dimmed` | aliases | `qwen4-35b-pi-dimmed` | New variant |
| T37 | 12-14 17:02 | `inklingdimmed` | discovery | :8130 in `provider_urls` (row still disabled) | New variant on an old port |
| T38 | 12-15 09:58 | `gptossdimmed` | aliases | `gpt-oss-120b-dimmed` = [itself] | New variant |
| T39 | 12-15 16:13 | `dsv41-1214` | backends, pools | `b-strata-dsv41` **re-enabled**, provider strata→vllm (row_id kept); `deepseek-v4.1-flash-1214` into `flash-local`; alias key `qwen4-35b` into the qwen4 pool | New DeepSeek checkpoint on a different engine |
| T40 | 12-15 16:13 | `dsv41-4slots` | backend capacity | `b-strata-dsv41` max_concurrency 1→**4** | Tune concurrency by hand |
| T41 | 12-15 16:16 | `qwen4-pi-pool` | pools | pi-xhigh and pi-dimmed into the `qwen4-35b` pool | Pool the new variants |
| T42 | 12-15 17:02 | `qwen27-alias` | aliases | `qwen3.8-27b` drops MTP-nvfp4 and MTP-4bit | Prune fallbacks |
| T43 | 12-16 18:49 | `flash-alias-dsv41` | aliases | DeepSeek-1214 appended to the Flash alias (**cross-family**) | Fallback chain |
| T44 | 12-16 20:00 | `q4fp8-fallback` | aliases | Qwen4 oQ4e-mtp appended to the Flash alias (**cross-family**) | Fallback chain onto the Macs |
| T45 | 12-16 20:07 | `basalt` | discovery, backends, aliases, pools | basalt provider and row :1920; Basalt-MXFP8 into the `qwen4-35b` alias and pool | New engine |
| T46 | 12-17 14:18 | `flash-dsv41-qwen4-fallback` | aliases, pools, policies, agent | Basalt-MXFP8 into the Flash alias and `flash-local`; oQ4e into `flash-local`; new policy `deepseek-flash-prefer-local-engine` (vllm, no cloud); `keep_awake` key appears | More fallback; pin DeepSeek to a local engine |
| T47 | 12-17 19:32 | `flash-mxfp8` | aliases, pools | Flash MXFP8 into both Flash aliases and `flash-local` | New quant |
| T48 | 12-18 14:21 | `pre-pool-qwen4-removal` | pools | oQ4e **removed** from `flash-local` | Revert part of T46 |
| T49 | 12-18 16:09 | `alias-drop-oQ4e` | aliases | oQ4e **removed** from the Flash alias | Revert T44 |
| T50 | 12-18 17:33 | `flashlocal-no-macs` | pools, strategy | **both Macs removed** from `flash-local` and `qwen4-35b` hosts; least_load→**local_spillover**; alias keys `qwen4-35b-uncensored`/`-a3b-uncensored` added as pool members | Revert T25: the Macs were slow Flash substitutes |
| T51 | 12-21 10:58 | `basalt-nano` | pools | `Mistral-5-Nano-Preview` into `flash-local` (**cross-family**) | New model on basalt :1920 |
| T52 | 12-21 10:58 | `shortnames-mistral-flash` | pools | `nemochonk-flash` into `flash-local` | New model |
| T53 | 12-21 13:54 | `nemochonk-iq3` | backends | row `b-553812490d2d` (:8142, max 4). The row_id is UI-generated; the earlier ones were hand-named | Register the engine |
| T54 | 12-21 14:52 | `flash-out-of-pool` → live | pools | `nemochonk-flash` **removed** from `flash-local` | Revert T52 the same day |

## Churn by area

Counted over the 54 transitions by `/tmp/claude-1000/s/832516765535/scratchpad/churn.py`, which flattens each TOML and diffs consecutive versions.

| Area | Versions touching it (of 54) | Key-level changes |
|------|------------------------------|-------------------|
| `routing.model_aliases` | **25** | 59 |
| pool `models` | **21** | 33 |
| backend rows: `enabled` key changed (incl. row add/remove) | 19 | 26 |
| backend rows: add, remove, other fields | 18 | 131 |
| `discovery` (providers, provider_urls, ignored_urls) | 11 | 18 |
| pool `hosts` | 10 | 25 |
| `routing.sources` | 8 | 79 |
| pool create/enable/delete | 6 | 13 |
| strategy / scoring / mesh_coordinator / follow_gateway_capacity | 6 | 9 |
| capacity and failure thresholds | 5 | 9 |
| `routing.policies` | 5 | 24 |
| swarm (peers, token) | 4 | 4 |
| cloud | 2 | 25 (verification metadata only) |

Most-churned single entities:
- **Aliases:** `qwen3.8-flash-next-uncensored` 10; `Qwen3.8-Flash-Next-Uncensored-NVFP4`, `qwen3.8-27b`, `qwen3.6-35b` and `qwen3.6:35b` 3 each.
- **Pools:** `flash-local` 13; `qwen4-35b` 6; `pool` and `pool-2` 5 each (both now deleted).
- **Backend rows:** `b-freetoken-gemma` 6 (true, custom, freetoken, false, true, false); `b-strata-dsv41` 4.
- **Settings that went in a circle:**
  - `default_strategy`: 4 changes, ended at its starting value
  - `spillover_max_local_in_flight`: 4 changes
  - honcho source `prefer_provider`: 4 changes
- **Enable flips on existing rows:** 10 flips in 6 versions (T05, T14, T16, T29 ×5, T35, T39).
- **Alias additions and reversals:** 13 aliases were created over the history and 8 were deleted (7 of them in T26). 4 cross-family alias additions; 2 reverted.

## Dead and conflicting entries in the current config

Each name was checked against `/netllm/v1/status` backend catalogs at snapshot time. "Live" means an online backend or peer advertises the model.

**1. Most alias targets and pool members are dead.** Only 9 of 45 referenced names are live:
- `Mistral-5-Nano-Preview`
- `Qwen3.8-27B-nvfp4`
- `Qwen4-35B-A3B-oQ4e-mtp`
- `bge-m3:latest`, `bge-m3-mlx-8bit`, `bge-m3-mlx-fp16`
- `gemma-4-26b-a4b-it-nvfp4`
- `gemma4:26b`
- `qwen3.8-27b` (case-insensitive match to the Mac mini's `Qwen3.8-27B`)

Across all 55 versions, 56 distinct model names were ever written, and 13 are live today.

| Entry | Targets | Live now |
|-------|---------|----------|
| alias `qwen3.8-flash-next-uncensored` | 7 (Flash NVFP4/MXFP8/FT022/MTP/4090, Qwen4 Basalt-MXFP8, DeepSeek-1214) | none (strata :8095 offline; 4090 host deleted in T26) |
| alias `Qwen3.8-Flash-Next-Uncensored-NVFP4` | 4 | none |
| aliases `qwen4-35b-uncensored`, `-a3b-uncensored`, `-pi`, `-a3b-pi`, `-pi-dimmed` | 1 each | none |
| alias `gpt-oss-120b-dimmed` | itself | none |
| aliases `deepseek-v4.1-flash` ⇄ `-uncensored` | each other | none (:8096 offline) |
| aliases `qwen3.6-35b` and `qwen3.6:35b` | 5 identical targets, including `nemotron-3.5-lightning-30b` (row disabled since T05) | none |
| alias `qwen3.8-27b-uncensored` | 2 | none |
| alias `qwen3.8-flash-next-uncensored-4090` | 1 (its host was deleted in T26) | none |
| alias `gemma-4-e4b-it-8bit` | itself, `gemma4:e4b` | none |
| alias `qwen4-35b` | Basalt-MXFP8, oQ4e-mtp | oQ4e-mtp (Macs only) |

**2. One model sits in overlapping groups across two families.**
- `Qwen4-35B-A3B-Basalt-MXFP8` belongs to the Flash alias, the `qwen4-35b` alias, the `flash-local` pool and the `qwen4-35b` pool, all at once.
- `flash-local` mixes 4 families: Qwen3.8 Flash, DeepSeek, Qwen4 and Mistral. Per `ModelPool` docs (`models.py:377`), a pool lets any listed host serve *any* listed model on overflow.

**3. The `qwen4-35b` pool has no effect.**
- Its hosts are `["27746295"]` (the gateway only, since T50).
- Its only live member, `Qwen4-35B-A3B-oQ4e-mtp`, runs only on the two Macs.
- 5 of its 9 members are dead and 3 are alias keys, not served IDs (`qwen4-35b`, `qwen4-35b-uncensored`, `qwen4-35b-a3b-uncensored`).
- `qwen3.8-27b-pi` (a different family, served on :8017, now offline) is also a member.

**4. Pools reference alias keys.** `flash-local` lists the alias keys `Qwen3.8-Flash-Next-Uncensored-NVFP4` and `deepseek-v4.1-flash`, and `qwen4-35b` lists 3 more. Pools and aliases share one namespace without saying so.

**5. Alias keys are also real served model IDs.** Several aliases are fallback lists attached to a concrete model name:
- `bge-m3-mlx-8bit` and `bge-m3-mlx-fp16` (served by the Macs, aliased to ollama `bge-m3:latest`)
- `Gemma-4-26B-A4B-NVFP4`, whose first live target is ollama `gemma4:26b`, a different quantisation. The `gemma4:26b` alias itself was deleted as dead in T26, yet that model is live.
- `deepseek-v4.1-flash`
- `Qwen3.8-Flash-Next-Uncensored-NVFP4`

**6. The policies conflict with the live engines.**
- `flash-next-uncensored-spread` and `flash-next-uncensored-alias-spread` differ only in letter case. Aliases match case-insensitively (`model_resolution.py:337`) but policy prefixes do not, so the same intent needs two rows.
- Both prefer `vllm` (T34), but the only Flash engine is strata :8095, and the vLLM Flash engine :8099 is offline.
- Both set `allow_cloud = true` while `[cloud] enabled = false`.
- `deepseek-flash-prefer-local-engine` prefers vllm; :8096 is offline.

**7. Some backend rows are tombstones, others are enabled but dead.**
- **Disabled but kept:** `b-freetoken-gemma`, `b-mimo-8018`, `b-inkling-8130`, `b-nemotron-8015`. :8015 and :8130 are *also* still listed in `discovery.provider_urls.vllm`, so the same engine is declared twice and only the disabled row stops it.
- **Enabled but refusing connections:** `b-penny-8099`, `b-qwen27pi-8017`, `b-strata-dsv41` (:8096), `b-553812490d2d` (:8142), and strata :8095.
- **Wrong name:** `row_id = "b-strata-dsv41"` has `provider = "vllm"` since T39.
- **Orphaned row:** `b-553812490d2d` serves `nemochonk-flash`, which was taken out of the pool in T54.

**8. Some source preferences are dangling, and some sources are inert.**
- `honcho` and `honcho-bg` have `prefer_provider = "freetoken"`, but freetoken :1919 is not registered (its row is disabled).
- `hermes-agent`, `deepseek` and `buzz` are all-default rows. Telemetry `by_source` today shows only `honcho`, `honcho-bg` and `default`.

**9. One peer is listed twice.** In `swarm.peers`, `http://100.72.59.239:11400` (Mac mini, VPN) and `http://10.0.0.32:11400` (Mac mini, LAN) are the same machine. `/netllm/v1/peers` lists both addresses under `098fceb0`.

**10. Four cloud settings disagree.**
- `cloud.enabled = false`
- `dashscope` has `enabled = true`, verified on 2026-08-11
- `fallback = "cloud"` and `cloud_priority = "cloud"`
- the Flash policies set `allow_cloud = true`, while every source sets `allow_cloud = false`

All of this is dormant today.

**11. The token does not protect inference.** `swarm.cluster_token` is set (`<redacted>`) but `require_token_for_inference = false`. This is the only `error` in `/netllm/v1/doctor`.

## Live mesh snapshot

| Node | Role / version | Hardware | Engine (backend) | Health | Models served | Measured (model-state) |
|------|----------------|----------|------------------|--------|---------------|------------------------|
| matthew-MS-7E59 (`27746295`, 10.0.0.29, VPN 100.72.128.178) | gateway, 0.5.4.1, `local_spillover` + `eta`, mesh_coordinator off | Ryzen 9 9950X3D, RTX PRO 6000 96 GB, 182 GB RAM | ollama :11434 | online | bge-m3:gpu, bge-m3:latest, gemma4:26b | bge-m3: 1,297 req today |
| | | | strata :8095 | **offline** (connection refused) | catalog still cached: Flash NVFP4 | still reports `loaded: true`, tg 64.6, TTFT 2,826 ms (stale) |
| | | | basalt :1920 | online | Mistral-5-Nano-Preview | tg 323, pp 4,372, TTFT 144 ms |
| | | | vllm :8099 / :8017 / :8096 / :8142 | **offline** ×4 | none | none |
| | | | freetoken :1919 | not registered (row disabled) | none | none |
| Matthews-Mac-mini.local (`098fceb0`, 10.0.0.32 / 10.0.0.21 / VPN 100.72.59.239) | peer, 0.5.4.1, `local_spillover` + **legacy** scoring, cap 8/8 | M4 Pro 64 GB | omlx (26 models), lmstudio (0) | online, RTT 8.4 ms | 26, of which 2 loaded: MarkItDown and Qwen4-35B-A3B-oQ4e-mtp | oQ4e: tg 85.8, pp 681, TTFT 777 ms |
| Matthews-MacBook-Pro.local (`48cacec9`, 10.0.0.18, VPN 100.72.112.241) | peer, 0.5.4.1, `local_spillover` + **legacy**, cap **4/12** | M4 Max 64 GB | omlx (19 models) | online, RTT 33.3 ms | 19, of which 2 loaded: MarkItDown and oQ4e-mtp | oQ4e: tg 105.7, pp 1,080, TTFT 461 ms; gemma-4-31b-it-8bit tg **8.5** (413 req today) |

**Traffic since the 06:11 restart (6.1 h): 4,427 requests.**

By backend:

| Backend | Requests |
|---------|----------|
| MacBook Pro | 1,491 |
| ollama | 1,297 |
| Mac mini | 1,009 |
| basalt :1920 | 597 (510 under its UUID plus 87 under its URL id) |
| strata :8095 | 33 |

By requested model:

| Requested model | Requests |
|-----------------|----------|
| `qwen4-35b` | 1,399 |
| `bge-m3:latest` | 1,297 |
| `Qwen4-35B-A3B-oQ4e-mtp` | 1,001 |
| `gemma-4-31b-it-8bit` | 413 |
| `Qwen3.8-Flash-Next-Uncensored-NVFP4` | 274 |
| `qwen3.8-flash-next-uncensored` | 25 |
| `Mistral-5-Nano-Preview` | 18 |

ETA scoring has made 4,728 decisions this session.

All-time counters in `stats.json` (since 2026-07-24):
- 1,255,753 requests
- 12.87 B prompt tokens
- 270 M completion tokens

Backend failures logged in journald, per day:

| Day | Failures |
|-----|----------|
| 12-11 | strata :8095 490 |
| 12-14 | :8095 616, :8099 616, :8017 496 |
| 12-15 | :8017 1,907, :8096 1,912, :8099 1,910, :8095 1,635, plus each Mac address about 110 |
| 12-16 | :8095 96, :8099 95 |
| 12-18 | :1919 50, :1920 54 |
| 12-21 | ollama 939, :8142 226, :8095 55, :1920 53 |
| 12-22 (so far) | :1920 202, :8095 89 |

Failure details:
- Several basalt and strata failures are "engine was killed by SIGTERM" or "engine stopped unexpectedly". These are the user swapping models on a fixed port.
- One Mac mini failure was `context_length_exceeded` (134,736 > 132,000).

Doctor results:
- **`/netllm/v1/doctor`:** 1 error (token without inference gating) and 2 warnings (peers run `legacy` scoring while the gateway runs `eta`). It reports "4 of 9 enabled backends healthy" as `ok: true` / info.
- **`./netllm doctor`:** only PATH and port-lock findings.
- **Neither:** checks for dead alias or pool references.

## Config-vs-reality gaps

1. **G1, enabled but dead.** 5 of 9 enabled backends refuse connections, and doctor treats this as info. The user's own way of handling it is to toggle `enabled` (T29, T35, T39).
2. **G2, names drift from catalogs.** 36 of 45 configured model names are not served anywhere. The schema gives `model_aliases` and pool `models`/`hosts` free-text widgets (`dict_list_strings`, `list_strings` in `/netllm/v1/config/schema`), with no catalog picker and no live/dead marker.
3. **G3, pool hosts versus where models live.** The `qwen4-35b` pool has no effect (hosts = gateway, model = Macs only).
4. **G4, silent cross-family substitution.** `flash-local`'s only live member is Mistral-5-Nano-Preview.
   - Counters: Flash-named requests 299 minus 33 on strata leaves about 266–284 elsewhere. Basalt :1920 took 597 requests, and the peers took about 313 fewer than `qwen4-35b`+oQ4e+gemma requested.
   - Basalt therefore served most Flash traffic and about 310 `qwen4-35b` requests today.
   - Basalt was restarted (SIGTERM) at least once today, so some of that traffic may predate the Mistral load.
   - Telemetry cannot settle it, because `by_model` is keyed by *requested* model only (`docs/telemetry-api.md:101`). No requested→served pair is recorded.
5. **G5, dangling preferences.** `prefer_provider` names a provider *type* (vllm, freetoken), not an engine. Today it points at engines that are down. With 5 vllm rows, "prefer vllm" cannot tell the DeepSeek engine from the Flash one.
6. **G6, one backend under several identities.**
   - basalt :1920 is counted under both `b3de32df-…` and `http://127.0.0.1:1920/v1` in `routed_requests`.
   - `profiles.json` has :8099 under both a URL id and UUID `c0109924…`.
   - `Qwen4-35B-A3B-Basalt-MXFP8` on :1920 is benched once as engine `strata` and once as `basalt`, because it was discovered before the basalt provider existed (T45).
7. **G7, stale state reported as fact.** model-state still shows strata Flash `loaded: true` while the engine is down. `/v1/models` still lists Flash NVFP4 and the alias `qwen3.8-flash-next-uncensored`.
8. **G8, settings drift between nodes.** Peers run `legacy` scoring and the MacBook Pro has capacity 4/12 against the gateway's 8/8. Peer `/netllm/v1/status` returns 401 without the cluster token, so peer config is visible only through the gateway's `peer_warnings`.
9. **G9, logs endpoint reads a dead file.** `/netllm/v1/logs` tails `~/.local/state/netllm/logs/agent.log`, last written 2026-08-12. The systemd service logs to journald, so the dashboard log view is 4 months stale.
10. **G10, display bug.** `./netllm models` prints `Host = matthew-MS-7E59` for remote peer rows. Model-state's `node` column has the right names.

## What the history says should be automated

| # | Automate | Evidence (timeline rows) | What real data could drive it |
|---|----------|--------------------------|-------------------------------|
| A1 | **Detect and prune dead references:** mark alias targets, pool members and rows not seen on any node for N days, and offer one-click prune | T26 (7 aliases, 4 pools, 1 row by hand), T29 (5 rows dimmed), T42, T48, T49, T54; 36/45 names dead today | `/netllm/v1/status` catalogs plus a "last seen" timestamp per (node, model) |
| A2 | **Learned fallback chains**, separate from aliases: rank candidates within a capability and family by measured quality, speed and reliability; never cross family unless the user opts in | T17, T23, T24, T28 (revert), T43, T44, T46, T47, T49 (revert); the Flash alias changed in 10 versions | bench `profiles.json`, live model-state EWMA, strata-eval quality suites, journald failure counts |
| A3 | **Follow engine swaps:** a port that changes model should re-register itself and update its served-model identity, instead of needing row toggles and new aliases | :8017 (T20, T29, T35), :8096 (T19, T29, T39, T40), :1920 (T45, then Flash MXFP8, then Mistral in T51), :8130 (T22, T29, T37) | engine `/v1/models` probes, SIGTERM/exit lines already parsed into failure messages |
| A4 | **Self-tuning circuit breaker:** derive failure thresholds and offline backoff from observed failure bursts | T04 (10→20), T30 (20→3); journald shows 1,600–1,900 failures per backend on 12-15 | journald failure lines, `offline_retry_s`, health history |
| A5 | **Concurrency learned per engine** from measured parallel efficiency and queueing | T03, T04, T05, T25 (spillover 12→2→8→32→8), T40 (dsv41 1→4); MacBook Pro cap differs from the gateway's | model-state `parallel_eff`, `samples`, telemetry in-flight, `capacity_rejections` |
| A6 | **Fold strategy choice into ETA:** strategy changed 4 times and returned to its start, and `scoring=eta` was added later | T05, T25, T26, T50, T31 | `scoring_stats` (4,728 ETA decisions, 442 sticky hits), `last_eta_decision.parts` |
| A7 | **Replace "prefer provider type" with "prefer fastest healthy engine for this model"**, and flag dangling preferences | T07, T08, T11, T18, T25, T34, T46; honcho prefers freetoken, which is not running | ETA scores per backend |
| A8 | **Pool host membership from measured ETA:** the Macs were added to Flash and Qwen4 pools and then removed | T25 (added), T27, T50 (removed: "flashlocal-no-macs") | Mac oQ4e tg 86–106 against local engines' 250–460 |
| A9 | **Case-insensitive policy prefixes**, or one normalized model-name namespace shared by aliases, pools and policies | T12 (two policies), T39 and T50 (alias keys used as pool members) | none needed |
| A10 | **Config history and undo built into the product:** each change kept as a diff with a label, so agents stop running `cp -p config.toml config.toml.bak-<label>` | all 52 hand-made backups | none needed |
| A11 | **Propagate mesh settings from the gateway**, or at least show a diff: scoring and capacity drift between nodes | doctor `swarm.peer_config` warnings ×2 | peer heartbeat already carries `routing_scoring` and `routing_capacity` |

## Data already on disk that could seed a model leaderboard

| Source | Location | Contents | Shape / caveats |
|--------|----------|----------|-----------------|
| **Bench profiles** | `~/.local/state/netllm/profiles.json` (v1) | 13 rows, 10 models, 4 engines (strata, vllm, freetoken, basalt), measured 12-09 to 12-21: decode tok/s, short/long prefill, TTFT, ctx, settings fingerprint, `stale` flag, netllm version, plus a machine profile | Keyed by `backend_id`, which changes (UUID versus URL), so there are duplicates. Fastest examples: basalt Qwen4-Basalt-MXFP8 at tg 459, long pp 185 k; freetoken gpt-oss-120b-dimmed at TTFT 1.9 s; DeepSeek-1214 on vllm at tg 56. Gateway only; peers' profiles are gossiped, not stored here. |
| **Live passive measurements** | `GET /netllm/v1/model-state` (in memory) | per (node, engine, model): EWMA prefill/decode, TTFT, `load_s`, `output_tokens_ewma`, `prompt_overhead`, `parallel_eff`, `samples`, source (`probe`/`passive`/`peer`), `bench` | **Lost on restart.** Diverges sharply from bench: strata Flash bench tg 262 / TTFT 34 ms against passive 64.6 / 2,826 ms under real load. A leaderboard needs both. |
| **Windowed traffic** | `GET /netllm/v1/telemetry` `router.windows` (in memory) | 60 s / 300 s / 24 h requests, tokens and throughput by backend, requested model, policy and source | Requested model only; no served model; no per-request outcome or quality |
| **All-time counters** | `~/.config/netllm/stats.json` | 1.26 M requests, 12.87 B prompt / 270 M completion tokens, total prefill/generation seconds since 2026-07-24 | Aggregate only, no per-model split. It also lives in the *config* dir rather than the state dir. |
| **Reliability** | `journalctl --user -u netllm` (since 2026-12-10) | per-backend failure lines with cause (connection refused, SIGTERM, mid-stream exit, context_length_exceeded) and HTTP access lines | Unstructured but parseable; the per-day table above came from a one-line awk script |
| **Quality / API conformance** | `/mnt/nvme-models/strata-eval/results/` (outside the repo) | 19 runs, 811 JSONL result lines; suites `api`, `quality`, `quality_think`, `perf`, `agent`, `soak`; models Flash NVFP4 (strata, freetoken, 4090), inkling-2-mini, ling-3.2-flash-abliterated; A/B reports `AB-REPORT-FINAL.md`, `BLACKWELL-AB-20261210-sm120perf.md` | The only quality signal on disk (for example Flash on strata scores quality 52/53 and quality_think 47/47 in `flashnext-strata-20261211T145809`; inkling scores API 25/34). netllm does not read it; `docs/dev-docs/engine-console-merge-plan.md` D9 plans to import only the API and perf subset. |
| **Repo-root `strata-4090-benchmark-*`** | `strata-4090-benchmark-{console.txt,results.jsonl,summary.json}` (tracked since `c8a65ce`) | One evalkit `perf` run (9/9 pass) of Flash NVFP4 on the RTX 4090 through tunnel `127.0.0.1:18095`, 2026-10-19: decode 86 tok/s, prefill 372–1,581 tok/s (1 k–128 k), TTFT 0.54 s short and 68.6 s at 128 k, concurrency-2 aggregate 77 tok/s, no prefix-cache speedup (1.0×) | **Byte-identical** to `/mnt/nvme-models/strata-eval/results/strata-4090-20261019T194449/results.jsonl`. No code reads it. It describes a backend (`b-strata-4090`) that was deleted in T26. Already flagged as hygiene finding F-136 in `docs/architecture/12-audit-2026-11-10.md`. Fine as a leaderboard seed row, but it belongs in the state dir or strata-eval, not the repo root. |
| **The config history itself** | `~/.config/netllm/config.toml.bak-*` | 54 dated, labelled transitions: when a model was added, demoted (removed from a fallback chain or pool) or dropped | A weak preference signal: a model removed within days of being added (T24→T28, T44→T49, T52→T54) is a human "this did not work" verdict |

A leaderboard keyed by (node, engine, model, settings fingerprint) could take:
- speed from bench rows and passive EWMA
- reliability from journald failures and health history
- quality from strata-eval suites
- usage from telemetry windows

That needs three changes first:
- persist model-state across restarts
- record the served model next to the requested one
- give each engine one stable identity instead of a UUID and a URL
