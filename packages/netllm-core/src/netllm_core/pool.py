"""Endpoint pool: routing strategies, health cache, batch sharding."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from typing import Any

from netllm_core.capabilities import model_capability
from netllm_core.health import (
    is_online,
    probe_agent_health_sync,
    probe_anthropic_compat_sync,
    probe_openai_compat_sync,
)
from netllm_core.mesh_capacity import (
    PeerCapacityView,
    backend_has_headroom,
    effective_backend_cap,
    local_agent_saturated,
    select_mesh_least_loaded,
    select_mesh_spillover,
)
from netllm_core.model_resolution import ModelResolver
from netllm_core.model_state import PEER_REPORT_LAG_S, ModelStateStore
from netllm_core.models import (
    AgentRole,
    Backend,
    MeshCoordinatorMode,
    ModelPool,
    RoutingStrategy,
)
from netllm_core.prefill_line import PrefillLines
from netllm_core.scoring import (
    ETA_STRATEGIES,
    STICKY_RATIO,
    STICKY_SLACK_S,
    RequestEstimate,
    ScoreCandidate,
    decision_inputs,
    filter_fit,
    score_candidates,
    sticky_eligible,
)

logger = logging.getLogger(__name__)

# Background health refresh skips cloud rows idle longer than this.
CLOUD_IDLE_PROBE_S = 900.0
# Session keys remembered for cache-warm affinity (LRU).
SESSION_SERVED_MAX = 4096
# Routing decisions kept for "why did it go there?" (model-state?decisions=N).
DECISION_HISTORY = 200
# acquire/release checkpoints kept per backend for mean_concurrency.
CONCURRENCY_HISTORY = 512

# Defaults; per-pool values come from [routing] config.
HEALTH_TTL_S = 30.0
OFFLINE_RETRY_S = 10.0
# When every match for a request is stopped, look again for an engine that has
# just started, at most this often.
STOPPED_RECHECK_S = 1.0
MAX_FAILURES = 3


@dataclass
class _HealthEntry:
    last_check: float = 0.0
    online: bool = True
    failures: int = 0
    # Wall-clock sibling of last_check (UI-3). Never used for freshness
    # arithmetic — a wall clock can jump backwards (NTP, sleep/wake) and
    # that must never widen or collapse the health TTL. Published only.
    last_check_epoch_s: float = 0.0
    # Nothing was listening at the last check (as opposed to an engine that
    # answered with an error, or was slow).
    refused: bool = False


# Capacity rejections: the backend is healthy but full right now (busy
# model reload, rate limit, memory guard). These must steer the request
# to another backend without counting toward the offline trip — tripping
# a loaded-but-working backend offline blackholes it for offline_retry_s
# while its work piles onto the survivors.
_CAPACITY_STATUS = {409, 429, 503, 507}
# Peer agents wrap upstream refusals in a 502, so the original status is
# only visible in the message body — match known capacity markers too.
_CAPACITY_MARKERS = (
    "prefill_memory_exceeded",
    "memory limit exceeded",
    "memory pressure",
    "is busy",
    "rate limit",
)


def is_capacity_error(status_code: int | None, message: str | None) -> bool:
    """True when an upstream failure means "full now", not "broken"."""
    if status_code in _CAPACITY_STATUS:
        return True
    msg = (message or "").lower()
    return any(marker in msg for marker in _CAPACITY_MARKERS)


# Wording engines use when a prompt is too large for them: over the model's
# context limit, or more than memory allows right now. Matched in the message
# because a peer agent re-wraps the engine's reply.
_TOO_LARGE_MARKERS = (
    "prefill_memory_exceeded",
    "prefill memory guard",
    "context_length_exceeded",
    "maximum context length",
    "prompt is too long",
)

# How long a refused prompt size is remembered. Short, because the limit is
# often free memory, which comes back.
TOO_LARGE_TTL_S = 300.0


def is_too_large_error(message: str | None) -> bool:
    """True when an upstream refused this request for its prompt size."""
    msg = (message or "").lower()
    return any(marker in msg for marker in _TOO_LARGE_MARKERS)


class RouterPool:
    """Manages backends with health cache and routing selection."""

    def __init__(
        self,
        *,
        allow_remote: bool = True,
        spillover_max_local_in_flight: int = 2,
        model_aliases: dict[str, list[str]] | None = None,
        model_pools: dict[str, ModelPool] | None = None,
        health_ttl_s: float = HEALTH_TTL_S,
        offline_retry_s: float = OFFLINE_RETRY_S,
        max_failures: int = MAX_FAILURES,
        max_in_flight_per_backend: int = 0,
        mesh_coordinator: MeshCoordinatorMode = "off",
        agent_role: AgentRole = "peer",
        agent_max_concurrency: int = 0,
    ) -> None:
        self._backends: list[Backend] = []
        self._health_cache: dict[str, _HealthEntry] = {}
        self._round_robin_idx = 0
        self.allow_remote = allow_remote
        self.spillover_max_local_in_flight = max(1, spillover_max_local_in_flight)
        self.model_aliases = model_aliases or {}
        self.model_pools = model_pools or {}
        self.health_ttl_s = health_ttl_s
        self.offline_retry_s = min(offline_retry_s, health_ttl_s)
        self.max_failures = max(1, max_failures)
        # 0 disables the cap. When set, selection prefers backends with
        # fewer than this many requests in flight (all strategies).
        self.max_in_flight_per_backend = max(0, max_in_flight_per_backend)
        self.mesh_coordinator = mesh_coordinator
        self.agent_role = agent_role
        self.agent_max_concurrency = max(0, agent_max_concurrency)
        self._peer_capacity: dict[str, PeerCapacityView] = {}
        # Our own active forwards per peer agent URL. Peer rows are
        # rebuilt from heartbeats on every refresh, so this ledger keeps
        # in-flight hop counts from being wiped between heartbeats.
        self._own_peer_hops: dict[str, int] = {}
        # Successful requests served per backend id — surfaces "peer is
        # discovered but idle" directly in status/dashboards.
        self.routed_counts: dict[str, int] = {}
        # Capacity rejections per backend id (backend full, not broken).
        self.capacity_rejections: dict[str, int] = {}
        # Pool requests that used capability-class fallback after candidacy
        # returned empty (surfaced in status/telemetry like shardless_fallbacks).
        self._capability_fallbacks = 0
        # Sticky (group_name, backend_id) -> served upstream id for pool overflow.
        self._pool_host_bindings: dict[tuple[str, str], str] = {}
        # Per-(backend, model) engine state — the state-aware routing
        # primitive (docs/state-aware-routing-plan.md item 1). Pruned with
        # the rows it describes.
        self.model_state = ModelStateStore()
        # time.monotonic() of the last acquire: "is this node idle?" for the
        # automatic baseline benchmark (item 1b). 0 = never.
        self.last_activity = 0.0
        # State-aware routing item 2: "legacy" | "eta" (routing.scoring),
        # overridable per call. last_eta_decision is the most recent ETA
        # pick with its components — for status/debugging only.
        self.scoring = "legacy"
        self.eta_decisions = 0
        self.last_eta_decision: dict[str, Any] | None = None
        # The latest decisions with the values they were scored on. Only
        # sizes and rates: never prompt text or session keys.
        self.eta_history: deque[dict[str, Any]] = deque(maxlen=DECISION_HISTORY)
        # Item 3: ETA picks that kept a conversation's sticky node vs. ones
        # that yielded because it was much slower (full nodes are filtered
        # out by the caps before scoring and never count as either).
        self.sticky_hits = 0
        # (backend id, served model) -> (prompt tokens refused as too large,
        # time.monotonic() when that is forgotten).
        self._too_large: dict[tuple[str, str], tuple[int, float]] = {}
        # Backends benched at once because nothing was listening.
        self.connect_cooldowns: dict[str, int] = {}
        # Set by the agent once its background state loop runs: a stale
        # (but present) health entry is served as-is and refreshed by the
        # loop (refresh_stale_health), so selection never blocks on a
        # probe. Rows with no entry at all are still probed on first use.
        self.serve_stale_health = False
        # monotonic time each backend last took a request (acquire).
        self._last_used: dict[str, float] = {}
        # In-flight integral per backend id: checkpoints (t, ∫in_flight dt,
        # in_flight after t) at every acquire/release, so the mean
        # concurrency over any recent request lifetime is exact (in_flight
        # is constant between checkpoints). Feeds the passive samples'
        # contention level (model_state.observe concurrency=).
        self._conc: dict[str, deque[tuple[float, float, int]]] = {}
        # This node's own in-flight requests per backend id: what
        # mean_concurrency integrates. Not ``Backend.in_flight``: a peer row
        # is rebuilt on every heartbeat from the peer's reported load (which
        # already includes our forwarded requests) plus our own hops, and a
        # release lands on whichever row object the request started on, so
        # that count double-counted and went stale between heartbeats (live:
        # a 6-way burst integrated to 18 and learned parallel_eff 10.9).
        self._own_in_flight: dict[str, int] = {}
        # When our requests to each backend (by base_url) finished, to
        # discount them from a lagging heartbeat or engine-queue report.
        self._own_done: dict[str, deque[float]] = {}
        # Session key -> backend this router last routed it to (LRU). Where
        # the conversation's prefix cache actually is; selection may run in
        # a worker thread, hence the lock.
        self._session_served: OrderedDict[str, str] = OrderedDict()
        # key -> (backend_id, engine-counted prefix that backend now holds
        # for this conversation), from the engine's own usage report.
        self._session_prefix: OrderedDict[str, tuple[str, int]] = OrderedDict()
        self._session_lock = threading.Lock()
        # Prompts sent under ETA scoring that each backend has yet to read.
        self._prefills = PrefillLines()
        self.sticky_yields = 0

    def _prune_model_state(self) -> None:
        self.model_state.prune({b.id for b in self._backends})

    def clear_pool_host_bindings(self) -> None:
        """Drop sticky pool→host model picks (after pool config edits)."""
        self._pool_host_bindings.clear()

    @property
    def capability_fallbacks(self) -> int:
        return self._capability_fallbacks

    def _pool_literal(self, model: str, *, exact_model_only: bool) -> bool:
        return not exact_model_only and self.resolver.request_in_enabled_group(model)

    @property
    def resolver(self) -> ModelResolver:
        """The single alias/group/catalog matcher (F-25).

        Built per access: it only holds a reference to the live alias map
        plus a parsed snapshot of the groups, so construction is cheap and
        a config reload can never be observed through a stale cache.
        """
        return ModelResolver(
            model_aliases=self.model_aliases,
            model_pools=self.model_pools,
            pool_host_bindings=self._pool_host_bindings,
        )

    @property
    def backends(self) -> list[Backend]:
        return list(self._backends)

    def set_backends(self, backends: list[Backend]) -> None:
        self._backends = backends

    def merge_backends(self, new_backends: list[Backend]) -> None:
        by_url = {b.base_url: b for b in self._backends}
        for b in new_backends:
            existing = by_url.get(b.base_url)
            if b.id.startswith("peer:"):
                # Peer rows arrive with heartbeat-reported load, which
                # already counts our forwarded requests (as of the
                # heartbeat). Our own live hops are a floor between
                # heartbeats; adding them double-counted every request.
                b.in_flight = self._peer_load(b.base_url, b.in_flight)
                if existing is not None:
                    b.latency_ema_ms = existing.latency_ema_ms
                # The rebuilt row's health defaults to "unknown", but the
                # gating truth lives in _health_cache (which survives the
                # merge). Hydrate the display fields so /status reports
                # what routing actually believes about the peer.
                cached = self._health_cache.get(b.cache_key())
                if cached is not None and cached.last_check > 0:
                    b.health.status = "online" if cached.online else "offline"
                    b.health.last_check = cached.last_check
                    b.health.last_check_epoch_s = cached.last_check_epoch_s
                if existing is not None and cached is not None and not cached.online:
                    if existing.health.detail:
                        b.health.detail = existing.health.detail
                    if existing.health.http_status is not None:
                        b.health.http_status = existing.health.http_status
                by_url[b.base_url] = b
                continue
            if existing is not None and not existing.id.startswith("peer:"):
                # Update in place to keep object identity: requests in
                # flight hold a reference to the existing instance, and
                # release() must decrement the same object that acquire()
                # incremented — replacing the row would leak its count.
                existing.id = b.id
                existing.provider = b.provider
                existing.api_format = b.api_format
                existing.api_key = b.api_key
                existing.enabled = b.enabled
                existing.local = b.local
                existing.agent_id = b.agent_id
                existing.health = b.health
                # Config-sourced knobs must land on the live row too, or a
                # hot-applied edit silently waits for a restart while the
                # dashboard reports the save succeeded.
                existing.max_concurrency = b.max_concurrency
                existing.cloud_provider = b.cloud_provider
                continue
            by_url[b.base_url] = b
        self._backends = list(by_url.values())

    def prune_local_rows(self, keep_urls: set[str]) -> None:
        """Drop non-peer, non-cloud rows the current config no longer backs.

        ``keep_urls`` is the caller's authoritative set: the URLs the
        current provider scan returned *plus* the URLs of every enabled
        ``[[routing.backends]]`` override (the agent synthesises a row for
        each, reachable or not, so an override whose probe merely failed is
        never pruned here).

        This used to be gated on ``b.provider in discovery.providers``,
        which inverted the intent: a row could only be pruned while its
        provider was still enabled, so removing a `[[routing.backends]]`
        override whose provider sits outside the discovery roster (or
        removing the provider from ``discovery.providers`` at all) left the
        row routable until restart. Peer rows (``prune_peer_rows``) and
        cloud rows (``prune_cloud_provider_rows``) own their own lifecycle
        and are skipped here — the only other producers of pool rows.

        In-flight requests hold their own Backend reference, so dropping
        the row is safe.
        """
        self._backends = [
            b
            for b in self._backends
            if b.id.startswith("peer:")
            or bool(b.cloud_provider)
            or b.base_url in keep_urls
        ]
        self._prune_model_state()

    def prune_cloud_provider_rows(self, keep_ids: set[str]) -> None:
        """Drop materialized [cloud.providers.*] rows no longer configured.

        Disabling a provider (or the cloud master switch) must remove its
        pool row immediately — otherwise a stale keyed row keeps
        attracting selection until restart. Legacy env-triggered injects
        (ids "anthropic-cloud" / "openai-cloud") are tagged with
        cloud_provider too, so they prune the same way when
        cloud.enabled=false.
        """
        self._backends = [
            b for b in self._backends if not b.cloud_provider or b.id in keep_ids
        ]
        self._prune_model_state()

    def prune_peer_rows(self, keep_urls: set[str]) -> None:
        """Drop peer-agent rows no longer present in the swarm registry.

        Without this, a pruned/dead peer's row lingers forever and keeps
        attracting selection attempts; its hop ledger entry would leak.
        """
        removed = [
            b
            for b in self._backends
            if b.id.startswith("peer:") and b.base_url not in keep_urls
        ]
        if not removed:
            return
        gone = {b.base_url for b in removed}
        self._backends = [b for b in self._backends if b.base_url not in gone]
        for url in gone:
            self._own_peer_hops.pop(url, None)
        self._prune_model_state()

    def backend_by_id(self, ref: str) -> Backend | None:
        """Resolve a pin reference: backend id, peer agent id, or base URL."""
        target = ref.strip()
        if not target:
            return None
        url_target = target.rstrip("/")
        for b in self._backends:
            if not b.enabled:
                continue
            if (
                b.id == target
                or b.id == f"peer:{target}"
                or b.base_url.rstrip("/") == url_target
            ):
                return b
        return None

    def _peer_load(self, base_url: str, reported: int) -> int:
        """A peer row's load: its heartbeat report minus our own requests
        that finished since it may have been taken, floored at our live
        hops. (May briefly under-count others' load; never shows our own
        finished work as a queue, which stacked bursts on the other peer.)"""
        live = self._own_peer_hops.get(base_url, 0)
        return max(live, reported - self._recently_finished(base_url))

    def _recently_finished(self, base_url: str) -> int:
        """Our own requests there that a load report may still be counting."""
        done = self._own_done.get(base_url)
        if not done:
            return 0
        horizon = time.monotonic() - PEER_REPORT_LAG_S
        # Not pruned here: selection can run in a worker thread while the
        # event loop appends.
        return sum(1 for t in tuple(done) if t >= horizon)

    def _rebuilt_row(self, backend: Backend) -> Backend | None:
        """The pool's current row for ``backend`` when it is a different
        object: peer rows are replaced on every heartbeat, while a request
        keeps the row it started on."""
        for b in self._backends:
            if b.id == backend.id and b.base_url == backend.base_url:
                return None if b is backend else b
        return None

    def acquire(self, backend: Backend) -> None:
        """Count a request as in flight on this backend."""
        backend.in_flight += 1
        current = self._rebuilt_row(backend)
        if current is not None:
            current.in_flight += 1
        self.last_activity = time.monotonic()
        self._last_used[backend.id] = self.last_activity
        own = self._own_in_flight.get(backend.id, 0) + 1
        self._own_in_flight[backend.id] = own
        self._conc_tick(backend.id, own, self.last_activity)
        if backend.id.startswith("peer:"):
            hops = self._own_peer_hops
            hops[backend.base_url] = hops.get(backend.base_url, 0) + 1

    def release(
        self, backend: Backend, estimate: RequestEstimate | None = None
    ) -> None:
        """Mark a request complete on this backend.

        ``estimate`` is the object selection was given for this request: it
        takes the request out of the backend's line of unread prompts.
        """
        if estimate is not None:
            self._prefills.drop(backend.id, estimate)
        backend.in_flight = max(0, backend.in_flight - 1)
        current = self._rebuilt_row(backend)
        if current is not None:
            # Keep the row routing reads in step, not just the stale one.
            current.in_flight = max(0, current.in_flight - 1)
        own = max(0, self._own_in_flight.get(backend.id, 0) - 1)
        self._own_in_flight[backend.id] = own
        self._conc_tick(backend.id, own, time.monotonic())
        if backend.id.startswith("peer:"):
            hops = self._own_peer_hops
            hops[backend.base_url] = max(0, hops.get(backend.base_url, 0) - 1)
        done = self._own_done.get(backend.base_url)
        if done is None:
            done = self._own_done[backend.base_url] = deque(maxlen=256)
        done.append(time.monotonic())

    def _conc_tick(self, backend_id: str, in_flight: int, now: float) -> None:
        hist = self._conc.get(backend_id)
        if hist is None:
            hist = self._conc[backend_id] = deque(maxlen=CONCURRENCY_HISTORY)
            hist.append((now, 0.0, in_flight))
            return
        t, integral, n = hist[-1]
        hist.append((now, integral + n * max(0.0, now - t), in_flight))

    def mean_concurrency(self, backend_id: str, duration_s: float) -> float:
        """Mean in-flight count on a backend over the last ``duration_s``
        (the request that just finished included). 1.0 when unknown."""
        hist = self._conc.get(backend_id)
        now = time.monotonic()
        if not hist or duration_s <= 0:
            return 1.0
        since = now - duration_s

        def integral_at(at: float) -> float | None:
            prev = None
            for t, integral, n in hist:
                if t > at:
                    break
                prev = (t, integral, n)
            if prev is None:
                return None
            t, integral, n = prev
            return integral + n * (at - t)

        start = integral_at(since)
        end = integral_at(now)
        if start is None or end is None:
            # Older than the kept history: the current level is the best
            # guess left (never below 1 — the request itself was running).
            return float(max(1, hist[-1][2]))
        return max(1.0, (end - start) / duration_s)

    def mark_failure(
        self,
        backend: Backend,
        *,
        capacity: bool = False,
        status_code: int | None = None,
        connect_error: bool = False,
    ) -> None:
        if capacity:
            # Backend is healthy but full (busy reload, rate limit,
            # memory guard): steer this request elsewhere via the
            # caller's exclude set, but never trip the backend offline —
            # it can take the very next request.
            self.capacity_rejections[backend.id] = (
                self.capacity_rejections.get(backend.id, 0) + 1
            )
            return
        # Agent-hop failures that reflect client/model mismatch on the
        # peer's local providers must not bench the whole peer row.
        if backend.id.startswith("peer:") and status_code in (400, 404):
            return
        key = backend.cache_key()
        entry = self._health_cache.setdefault(key, _HealthEntry())
        entry.failures += 1
        # Nothing listening: cool down now instead of after max_failures
        # tries. A dead engine shows 0 in flight, so load-aware selection
        # would otherwise keep picking it (live: 43 "Connection error"
        # attempts in 24 min with max_backend_failures = 20). The offline
        # re-probe (offline_retry_s) is the cooldown's exit. Peer rows keep
        # the N-failure rule: they have alternate paths and heartbeats.
        immediate = connect_error and not backend.id.startswith("peer:")
        if immediate:
            self.connect_cooldowns[backend.id] = (
                self.connect_cooldowns.get(backend.id, 0) + 1
            )
        if immediate or entry.failures >= self.max_failures:
            entry.online = False
            entry.refused = immediate
            # Stamp the trip time so the offline re-probe window
            # (offline_retry_s) counts from now, not the last probe.
            entry.last_check = time.monotonic()
            entry.last_check_epoch_s = time.time()
            backend.health.status = "offline"
            backend.health.last_check_epoch_s = entry.last_check_epoch_s

    def _served_key(
        self, model: str, backend: Backend, exact_model_only: bool
    ) -> tuple[str, str]:
        served = self.resolver.upstream_model(
            model, backend, exact_model_only=exact_model_only
        )
        return backend.id, served or model

    def note_too_large(
        self,
        backend: Backend,
        model: str,
        prompt_tokens: int,
        *,
        exact_model_only: bool = False,
    ) -> None:
        """``backend`` refused a prompt of this (estimated) size."""
        if prompt_tokens <= 0:
            return
        key = self._served_key(model, backend, exact_model_only)
        now = time.monotonic()
        known = self._too_large.get(key)
        if known is not None and now < known[1]:
            prompt_tokens = min(prompt_tokens, known[0])
        self._too_large[key] = (prompt_tokens, now + TOO_LARGE_TTL_S)

    def note_prompt_served(
        self,
        backend: Backend,
        model: str,
        prompt_tokens: int,
        *,
        exact_model_only: bool = False,
    ) -> None:
        """A prompt this size worked: forget a refusal it disproves."""
        if not self._too_large:
            return
        key = self._served_key(model, backend, exact_model_only)
        known = self._too_large.get(key)
        if known is not None and prompt_tokens >= known[0]:
            self._too_large.pop(key, None)

    def _without_too_large(
        self,
        rows: list[Backend],
        model: str,
        estimate: RequestEstimate | None,
        *,
        exact_model_only: bool = False,
    ) -> list[Backend]:
        """``rows`` minus those that recently refused a prompt this size."""
        need = estimate.prompt_tokens if estimate is not None else 0
        if not self._too_large or need <= 0:
            return rows
        now = time.monotonic()
        kept: list[Backend] = []
        for b in rows:
            known = self._too_large.get(self._served_key(model, b, exact_model_only))
            if known is None or now >= known[1] or need < known[0]:
                kept.append(b)
        return kept

    def mark_success(self, backend: Backend, latency_ms: float | None = None) -> None:
        key = backend.cache_key()
        entry = self._health_cache.setdefault(key, _HealthEntry())
        entry.failures = 0
        entry.online = True
        entry.refused = False
        entry.last_check = time.monotonic()
        entry.last_check_epoch_s = time.time()
        backend.health.status = "online"
        backend.health.last_check_epoch_s = entry.last_check_epoch_s
        self.routed_counts[backend.id] = self.routed_counts.get(backend.id, 0) + 1
        if latency_ms is not None:
            if backend.latency_ema_ms <= 0:
                backend.latency_ema_ms = float(latency_ms)
            else:
                backend.latency_ema_ms = 0.8 * backend.latency_ema_ms + 0.2 * latency_ms

    def any_health_stale(self) -> bool:
        """True when selecting a backend could trigger a sync HTTP probe.

        Callers use this to decide whether selection needs a worker
        thread (probe possible) or can stay on the event loop (all
        health entries fresh — pure in-memory work).
        """
        now = time.monotonic()
        for b in self._backends:
            if not b.enabled:
                continue
            cached = self._health_cache.get(b.cache_key())
            if cached is None:
                return True
            if self.serve_stale_health:
                continue
            if now - cached.last_check >= self._freshness_s(cached):
                return True
        return False

    def refresh_stale_health(self) -> int:
        """Probe every enabled row whose entry is missing or stale.

        Blocking (sync probes): the agent runs it in a worker thread from
        its background loop. Returns the number of rows probed. Cloud rows
        are skipped unless they took a request in the last
        CLOUD_IDLE_PROBE_S: an idle mesh must not poll every provider's
        /models every health_ttl_s (~17k calls a day for six providers).
        An idle cloud row keeps its last status (and stays a candidate);
        once used, the next pass refreshes it.
        """
        now = time.monotonic()
        probed = 0
        for b in list(self._backends):
            if not b.enabled:
                continue
            if b.cloud_provider and (
                now - self._last_used.get(b.id, float("-inf")) > CLOUD_IDLE_PROBE_S
            ):
                continue
            cached = self._health_cache.get(b.cache_key())
            if cached is None or now - cached.last_check >= self._freshness_s(cached):
                probed += 1
                try:
                    self.is_healthy(b, force_refresh=True)
                except Exception as exc:
                    # One bad row (key resolution, a probe bug) must not
                    # abort the pass: under serve_stale_health every row
                    # after it would keep its cached status forever, a dead
                    # engine included. Treat the failure as offline.
                    logger.warning("health refresh failed for %s: %s", b.id, exc)
                    self._record_probe_error(b, exc)
        return probed

    def _record_probe_error(self, backend: Backend, exc: Exception) -> None:
        now, now_epoch = time.monotonic(), time.time()
        self._health_cache[backend.cache_key()] = _HealthEntry(
            last_check=now, online=False, failures=0, last_check_epoch_s=now_epoch
        )
        backend.health.status = "error"
        backend.health.detail = f"health refresh failed: {exc}"[:200]
        backend.health.last_check = now
        backend.health.last_check_epoch_s = now_epoch

    def _freshness_s(self, entry: _HealthEntry) -> float:
        """Offline entries re-probe sooner than the healthy TTL so a
        backend tripped by transient failures is not blackholed."""
        return self.health_ttl_s if entry.online else self.offline_retry_s

    def is_healthy(self, backend: Backend, *, force_refresh: bool = False) -> bool:
        if not backend.enabled:
            return False
        key = backend.cache_key()
        cached = self._health_cache.get(key)
        now = time.monotonic()
        if (
            not force_refresh
            and cached is not None
            and (
                self.serve_stale_health
                or now - cached.last_check < self._freshness_s(cached)
            )
        ):
            return cached.online
        probe_key = backend.resolve_api_key() or None
        if backend.id.startswith("peer:"):
            t0 = time.monotonic()
            status = probe_agent_health_sync(backend.base_url)
            if is_online(status):
                self.model_state.observe_rtt(
                    backend.id, (time.monotonic() - t0) * 1000.0
                )
        elif backend.api_format == "anthropic":
            # Prefer a model this backend is known to serve, so the Messages
            # fallback (only reached when the provider has no /v1/models) does
            # not depend on a hardcoded Anthropic model id being valid there.
            served = backend.health.models
            status = probe_anthropic_compat_sync(
                backend.base_url,
                api_key=probe_key,
                fallback_model=served[0] if served else None,
            )
        else:
            status = probe_openai_compat_sync(backend.base_url, api_key=probe_key)
        online = is_online(status)
        now_epoch = time.time()
        self._health_cache[key] = _HealthEntry(
            last_check=now,
            online=online,
            failures=0,
            last_check_epoch_s=now_epoch,
            refused=status.get("status") == "offline",
        )
        backend.health.status = status.get("status", "unknown")
        backend.health.http_status = status.get("http_status")
        backend.health.detail = status.get("detail")
        probed_models = status.get("models") or []
        if backend.id.startswith("peer:"):
            # Catalog comes from heartbeats; reachability probe is /health only.
            if probed_models:
                backend.health.models = probed_models
                backend.health.model_count = status.get("model_count", 0)
        elif probed_models or online:
            # A failed probe keeps the last known catalog (heartbeat- or
            # probe-sourced) instead of wiping it to [] and breaking
            # model matching until the next heartbeat.
            backend.health.models = probed_models
            backend.health.model_count = status.get("model_count", 0)
        backend.health.last_check = now
        backend.health.last_check_epoch_s = now_epoch
        return online

    def refresh_peer_health(self, *, force: bool = False) -> None:
        """Re-probe peer-agent rows via GET /health (never /v1/models)."""
        for b in self._backends:
            if not b.enabled or not b.id.startswith("peer:"):
                continue
            if force:
                self.is_healthy(b, force_refresh=True)
                continue
            cached = self._health_cache.get(b.cache_key())
            now = time.monotonic()
            if cached is None or not cached.online:
                self.is_healthy(b)
            elif now - cached.last_check >= self._freshness_s(cached):
                self.is_healthy(b)

    def cached_online(self, backend: Backend) -> bool:
        """This pool's current belief about a backend, without probing.

        For observers (metrics, status display) that want the router's view
        rather than fresh truth. `is_healthy` blocks on a synchronous HTTP
        probe whenever the cache entry is stale, so calling it from an async
        request path stalls the whole event loop — the reason
        `_update_health_metrics` now reads through here for every row, not
        just peers (docs/architecture/07-findings-register.md F-03).

        An unprobed backend counts as online: the same optimistic default
        `is_healthy` starts from, so a fresh row is not reported down before
        anything has actually tried it.
        """
        cached = self._health_cache.get(backend.cache_key())
        if cached is None:
            return True
        return cached.online

    def cached_peer_online(self, backend: Backend) -> bool:
        """Deprecated alias for `cached_online` — kept for one release."""
        return self.cached_online(backend)

    # F-25: model_names_for / _backend_matches_host_ref /
    # pool_models_for_backend / resolve_via_pool / _serves_model all lived
    # here and were matcher A (plus half of matcher B). They are gone: the
    # single walk now lives in netllm_core.model_resolution.ModelResolver,
    # reachable as `self.resolver`.

    def known_models(
        self, *, limit: int = 25, capability: str | None = None
    ) -> list[str]:
        """Distinct model IDs across enabled backends (for 404 messages)."""
        return self.resolver.known_models(
            self._backends, limit=limit, capability=capability
        )

    def stopped_engines(self) -> list[Backend]:
        """Enabled engines on this machine where nothing is listening and whose
        models are unknown. They can't be matched to a request, only reported."""
        return [b for b in self._backends if b.enabled and self._stopped_blind(b)]

    def _stopped_blind(self, backend: Backend) -> bool:
        # Local only: a cloud row made from the caller's own key has no catalog
        # either, and one refused connection must not rule it out.
        if not backend.local or backend.health.models:
            return False
        cached = self._health_cache.get(backend.cache_key())
        return cached is not None and cached.refused

    def _split_by_health(
        self, rows: list[Backend]
    ) -> tuple[list[Backend], list[Backend]]:
        """``(up, last_resort)`` for rows that match a request.

        An unknown catalog means "might serve anything", which is useful for
        a running engine with no ``/models`` route. For a stopped one it
        would claim every request, so those are dropped. A stopped engine
        that is known to have the model stays as the last resort: it may
        have been refused during a restart that has since finished.
        """
        up: list[Backend] = []
        last_resort: list[Backend] = []
        for b in rows:
            if (b.health.status == "online" and b.health.models) or self.is_healthy(b):
                up.append(b)
            elif not self._stopped_blind(b):
                last_resort.append(b)
        return up, last_resort

    def _collect_literal_and_overflow(
        self,
        model: str,
        *,
        local_only: bool = False,
        exact_model_only: bool = False,
        extra_candidates: list[Backend] | None = None,
    ) -> tuple[list[Backend], list[Backend]]:
        """Return (literal, pool-overflow-only) tiers without probing twice.

        Running backends only. With none, ``backends_for_model`` decides what
        is worth a last try.
        """
        resolver = self.resolver
        pool_literal = self._pool_literal(model, exact_model_only=exact_model_only)
        searchable = (
            [*self._backends, *extra_candidates] if extra_candidates else self._backends
        )
        literal: list[Backend] = []
        overflow: list[Backend] = []
        for b in searchable:
            if not b.enabled:
                continue
            if not b.local and not self.allow_remote:
                continue
            if local_only and not b.local:
                continue
            models = b.health.models
            if not models and self.is_healthy(b):
                models = b.health.models
            if not models and b.offline_models:
                continue
            if exact_model_only:
                if resolver.serves(
                    model,
                    b,
                    served=models,
                    allow_group_overflow=False,
                    pool_literal=pool_literal,
                ):
                    literal.append(b)
                continue
            if resolver.serves(
                model,
                b,
                served=models,
                allow_group_overflow=False,
                pool_literal=pool_literal,
            ):
                literal.append(b)
            elif resolver.serves(
                model,
                b,
                served=models,
                allow_group_overflow=True,
                pool_literal=pool_literal,
            ):
                overflow.append(b)
        literal_ids = {b.id for b in literal}
        overflow = [b for b in overflow if b.id not in literal_ids]

        return self._split_by_health(literal)[0], self._split_by_health(overflow)[0]

    def _collect_model_backends(
        self,
        model: str,
        *,
        allow_pool_overflow: bool,
        local_only: bool = False,
        exact_model_only: bool = False,
        extra_candidates: list[Backend] | None = None,
    ) -> tuple[list[Backend], list[Backend]]:
        """One phase of request-aware pool candidacy (alias-only or +overflow),
        as ``(up, last_resort)``."""
        resolver = self.resolver
        pool_literal = self._pool_literal(model, exact_model_only=exact_model_only)
        searchable = (
            [*self._backends, *extra_candidates] if extra_candidates else self._backends
        )

        matched: list[Backend] = []
        reported_stopped: list[Backend] = []
        group_overflow = allow_pool_overflow and not exact_model_only
        for b in searchable:
            if not b.enabled:
                continue
            if not b.local and not self.allow_remote:
                continue
            if local_only and not b.local:
                continue
            models = b.health.models
            if not models and self.is_healthy(b):
                models = b.health.models

            def serves(catalog: list[str], backend: Backend = b) -> bool:
                return resolver.serves(
                    model,
                    backend,
                    served=catalog,
                    allow_group_overflow=group_overflow,
                    pool_literal=pool_literal,
                )

            if not b.offline_models:
                if serves(models):
                    matched.append(b)
            elif models and serves(models):
                matched.append(b)
            elif serves(b.offline_models):
                reported_stopped.append(b)
        up, last_resort = self._split_by_health(matched)
        return up, last_resort + reported_stopped

    def backends_for_model(
        self,
        model: str,
        *,
        local_only: bool = False,
        exact_model_only: bool = False,
        extra_candidates: list[Backend] | None = None,
    ) -> list[Backend]:
        """Candidate backends for `model`.

        `extra_candidates` are request-scoped rows that must be routable for
        this one request without ever entering the pool — used for cloud
        backends whose credential came from the calling request, so one
        caller's key can never serve another's (F-04). They participate in
        selection exactly like pooled rows; only their lifetime differs.

        When ``exact_model_only`` is True (agent-hop requests whose model was
        already resolved upstream), pool catch-all bypass is disabled so the
        terminating peer routes the forwarded model name literally instead of
        substituting another pool member model.
        """
        collect_kw = dict(
            local_only=local_only,
            exact_model_only=exact_model_only,
            extra_candidates=extra_candidates,
        )

        def match() -> tuple[list[Backend], list[Backend]]:
            # A running pool member beats a stopped engine that lists the
            # requested name: covering for it is what the pool is for.
            literal, literal_rest = self._collect_model_backends(
                model, allow_pool_overflow=False, **collect_kw
            )
            if literal:
                return literal, []
            overflow, overflow_rest = self._collect_model_backends(
                model, allow_pool_overflow=True, **collect_kw
            )
            return overflow, literal_rest or overflow_rest

        up, last_resort = match()
        if up:
            return up
        if last_resort:
            # An engine that started since its last check must not wait for
            # the background refresh while requests go to a stopped one.
            if not self._recheck_stopped():
                return last_resort
        else:
            # Catalogs may be stale (model pulled moments ago) — refresh once
            # and rematch instead of spraying every backend.
            for b in self._backends:
                if b.enabled and b.local:
                    self.is_healthy(b, force_refresh=True)
        up, last_resort = match()
        return up or last_resort

    def _recheck_stopped(self) -> bool:
        """Probe local engines that refused their last connection; True when
        one now answers. A refusal costs about a millisecond, and
        ``STOPPED_RECHECK_S`` bounds how often an outage pays it."""
        now = time.monotonic()
        started = False
        for b in list(self._backends):
            cached = self._health_cache.get(b.cache_key())
            if (
                b.enabled
                and b.local
                and cached is not None
                and cached.refused
                and now - cached.last_check >= STOPPED_RECHECK_S
            ):
                started = self.is_healthy(b, force_refresh=True) or started
        return started

    def select_backend(
        self,
        model: str,
        strategy: RoutingStrategy,
        *,
        shard_key: str | None = None,
        attempt: int = 1,
        local_only: bool = False,
        exact_model_only: bool = False,
        prefer_provider: str | None = None,
        prefer_cloud: bool = False,
        exclude_ids: set[str] | None = None,
        cloud_provider_allowlist: frozenset[str] | None = None,
        extra_candidates: list[Backend] | None = None,
        required_capability: str | None = None,
        scoring: str | None = None,
        estimate: RequestEstimate | None = None,
    ) -> Backend | None:
        use_eta = (scoring or self.scoring) == "eta"
        substitute_ids: set[str] = set()
        if (
            not use_eta
            and not local_only
            and not exact_model_only
            and strategy == "local_spillover"
            and self.resolver.request_in_enabled_group(model)
        ):
            pooled = self._select_local_spillover_pooled(
                model,
                exclude_ids=exclude_ids,
                prefer_provider=prefer_provider,
                cloud_provider_allowlist=cloud_provider_allowlist,
                extra_candidates=extra_candidates,
                estimate=estimate,
            )
            if pooled is not None:
                return pooled

        if local_only:
            all_candidates = self.backends_for_model(
                model,
                local_only=True,
                exact_model_only=exact_model_only,
                extra_candidates=extra_candidates,
            )
        else:
            # One mesh-wide candidacy pass: pool overflow (phase 2) runs only
            # when no backend serves the requested name literally (D19). A
            # separate local_only pass used to re-run phase 2 on locals alone
            # and inject wrong pool substitutions (e.g. nemotron/bge answering
            # for gemma) that then won local_spillover over peers serving the
            # requested model.
            mesh_candidates: list[Backend] = []
            if (
                use_eta
                and not exact_model_only
                and self.resolver.request_in_enabled_group(model)
            ):
                # ETA replaces the pooled local_spillover tier logic: literal
                # hosts and pool substitutes compete in one scored list, the
                # substitutes carrying SUBSTITUTE_PENALTY_S.
                literal, overflow = self._collect_literal_and_overflow(
                    model, extra_candidates=extra_candidates
                )
                if literal:
                    mesh_candidates = literal + overflow
                    substitute_ids = {b.id for b in overflow}
            if not mesh_candidates:
                mesh_candidates = self.backends_for_model(
                    model,
                    exact_model_only=exact_model_only,
                    extra_candidates=extra_candidates,
                )
            local = [b for b in mesh_candidates if b.local]
            remote = [b for b in mesh_candidates if not b.local]
            all_candidates = local + remote
        if exclude_ids:
            # Backends that already failed this request: never burn retry
            # attempts re-hitting them — walk on to the next candidate
            # (typically a healthy LAN peer) instead.
            all_candidates = [b for b in all_candidates if b.id not in exclude_ids]
        # A remembered refusal is a guess about now: if it would rule out
        # everyone, try them anyway.
        all_candidates = (
            self._without_too_large(
                all_candidates, model, estimate, exact_model_only=exact_model_only
            )
            or all_candidates
        )
        if not all_candidates:
            return self._select_capability_pool_fallback(
                model,
                required_capability,
                strategy=strategy,
                shard_key=shard_key,
                attempt=attempt,
                local_only=local_only,
                exact_model_only=exact_model_only,
                prefer_provider=prefer_provider,
                prefer_cloud=prefer_cloud,
                exclude_ids=exclude_ids,
                cloud_provider_allowlist=cloud_provider_allowlist,
                extra_candidates=extra_candidates,
            )

        if prefer_provider:
            preferred = [b for b in all_candidates if b.provider == prefer_provider]
            if preferred:
                all_candidates = preferred

        if cloud_provider_allowlist:
            # A source's cloud_providers allowlist only ever narrows
            # which cloud-tagged rows are reachable -- local/peer
            # (non-cloud) candidates are never affected.
            all_candidates = [
                b
                for b in all_candidates
                if not b.cloud_provider or b.cloud_provider in cloud_provider_allowlist
            ]
            if not all_candidates:
                return None

        if prefer_cloud:
            # cloud.fallback = "local" (cloud-primary): steer every
            # strategy toward materialized cloud backends first. Once all
            # cloud candidates land in exclude_ids (tried/failed), this
            # narrows to nothing and falls through to the full set —
            # the same empty-preferred-list fallback prefer_provider uses
            # above — so the local mesh becomes the retry fallback tier.
            cloud_candidates = [b for b in all_candidates if b.cloud_provider]
            if cloud_candidates:
                all_candidates = cloud_candidates

        if self.max_in_flight_per_backend > 0 or any(
            b.max_concurrency > 0 for b in all_candidates
        ):
            # Back-pressure guardrail for every strategy: don't stack
            # more work on a saturated backend while an alternative has
            # headroom. When all candidates are at the cap, fall through
            # to normal selection rather than failing the request.
            #
            # Per-backend b.max_concurrency (self-declared by a peer via
            # agent.max_concurrency in its heartbeat, or a manual
            # BackendOverride) wins over the pool-wide
            # max_in_flight_per_backend when set — a machine's own
            # declared ceiling is authoritative for its own row.
            def _under_cap(b: Backend) -> bool:
                return self._under_cap(b)

            under_cap = [b for b in all_candidates if _under_cap(b)]
            if under_cap:
                all_candidates = under_cap

        if self.mesh_coordinator_enabled and local_agent_saturated(
            self._backends, self.agent_max_concurrency
        ):
            remotes = [b for b in all_candidates if not b.local]
            if remotes:
                all_candidates = remotes

        if use_eta:
            inputs = filter_fit(
                self._score_inputs(
                    model,
                    all_candidates,
                    exact_model_only=exact_model_only,
                    substitute_ids=substitute_ids,
                ),
                estimate or RequestEstimate(),
            )
            if strategy in ETA_STRATEGIES:
                return self._eta_pick(inputs, estimate or RequestEstimate(), strategy)
            # round_robin / failover / batch_shard keep their ordering
            # contract; they only lose context misfits.
            keep = {c.backend.id for c in inputs}
            all_candidates = [b for b in all_candidates if b.id in keep]

        if strategy == "auto":
            # Shard-context requests are mapped to batch_shard by the
            # agent before reaching the pool; everything else balances
            # by live load.
            strategy = "least_load"

        if strategy == "failover":
            if exclude_ids:
                # Failed candidates are already filtered out, so the first
                # remaining backend is the next untried one in preference
                # order (local before remote).
                return all_candidates[0]
            idx = min(max(attempt - 1, 0), len(all_candidates) - 1)
            return all_candidates[idx]

        if strategy == "round_robin":
            b = all_candidates[self._round_robin_idx % len(all_candidates)]
            self._round_robin_idx += 1
            return b

        if strategy == "least_load":
            if self.mesh_coordinator_enabled:
                picked, self._round_robin_idx = select_mesh_least_loaded(
                    all_candidates,
                    cap_for=self._cap_for_backend,
                    round_robin_idx=self._round_robin_idx,
                )
                return picked
            # min() breaks ties by returning the first element, and
            # all_candidates is local-then-remote — so every exact tie
            # (very common at small in-flight counts, e.g. both at 0 or
            # both at 1) silently favored local forever, starving peers
            # of anything but strictly-lower-load selections. Rotate
            # fairly among tied candidates instead; unchanged when
            # there's a single clear minimum (the common case).
            lowest = min(b.in_flight for b in all_candidates)
            tied = [b for b in all_candidates if b.in_flight == lowest]
            if len(tied) == 1:
                return tied[0]
            b = tied[self._round_robin_idx % len(tied)]
            self._round_robin_idx += 1
            return b

        if strategy == "latency_weighted":
            with_latency = [b for b in all_candidates if b.latency_ema_ms > 0]
            pool = with_latency or all_candidates
            return min(pool, key=lambda x: x.latency_ema_ms)

        if strategy == "local_first":
            local_pool = [b for b in all_candidates if b.local]
            pool = (
                local_pool if local_pool else [b for b in all_candidates if not b.local]
            )
            if not pool:
                return None
            if shard_key and len(pool) > 1:
                idx = shard_index(shard_key, pool)
                return pool[idx]
            return pool[0]

        if strategy == "local_spillover":
            return self._select_local_spillover(all_candidates)

        if strategy == "batch_shard" and shard_key:
            idx = shard_index(shard_key, all_candidates)
            return all_candidates[idx]

        return all_candidates[0]

    def _score_inputs(
        self,
        model: str,
        candidates: list[Backend],
        *,
        exact_model_only: bool,
        substitute_ids: set[str],
    ) -> list[ScoreCandidate]:
        """Join each candidate with its model_state rows and peer RTT."""
        store = self.model_state
        out: list[ScoreCandidate] = []
        for b in candidates:
            try:
                served = self.resolver.upstream_model(
                    model, b, exact_model_only=exact_model_only
                )
            except Exception:
                served = model
            rows = [
                st
                for name in dict.fromkeys((served or model, model))
                if (st := store.get(b.id, name)) is not None
            ]
            out.append(
                ScoreCandidate(
                    backend=b,
                    states=rows,
                    rtt_ms=store.rtt_ms.get(b.id, 0.0),
                    substitute=b.id in substitute_ids,
                    own_finished=self._recently_finished(b.base_url),
                    prefill_wait_s=self._prefills.wait_s(b.id),
                )
            )
        return out

    def _eta_pick(
        self,
        inputs: list[ScoreCandidate],
        estimate: RequestEstimate,
        strategy: str,
        *,
        sticky_id: str | None = None,
    ) -> Backend | None:
        request = estimate  # the caller's object; ``release`` is given it too
        key = estimate.session_key
        served_by = self._session_served_by(key) if key else None
        cache_warm = False
        if sticky_id is None and key and len(inputs) > 1:
            # The node that last served this key holds its prefix cache, so
            # it is the sticky node. A key this router never sent anywhere
            # has no cache to protect: plain ETA places it (exact ties
            # rotate), and it sticks from its second turn on.
            served = next((c for c in inputs if c.backend.id == served_by), None)
            if served is not None and sticky_eligible(served, inputs):
                sticky_id = served.backend.id
                cache_warm = True
            elif served is not None:
                # Over its load bound, offline or cold: no affinity this
                # turn (plain ETA decides). Affinity resumes once the node
                # has headroom.
                self.sticky_yields += 1
        elif sticky_id is not None:
            cache_warm = sticky_id == served_by
        measured = (
            self._measured_session_prefix(key, sticky_id)
            if cache_warm and key and sticky_id is not None
            else None
        )
        if measured is not None:
            # The engine told us what it holds for this conversation on this
            # node (its previous turn's prompt, hidden prompt included):
            # that replaces the chars/4 guess of the earlier messages.
            estimate = replace(
                estimate, cached_prefix_tokens=measured, cached_prefix_measured=True
            )
        elif not cache_warm and estimate.cached_prefix_tokens:
            # A derived key (model + system + first message) can collide
            # across unrelated conversations with the same boilerplate
            # opening, so the cached-prefix discount applies only where this
            # router actually sent that key before.
            estimate = replace(estimate, cached_prefix_tokens=0)
        scored = score_candidates(
            inputs, estimate, strategy=strategy, sticky_id=sticky_id
        )
        if not scored:
            return None
        best_eta = min(s.eta_s for s in scored)
        sticky = next((s for s in scored if s.backend.id == sticky_id), None)
        if sticky is not None and sticky.eta_s <= (
            best_eta * STICKY_RATIO + STICKY_SLACK_S
        ):
            pick = sticky
            self.sticky_hits += 1
        else:
            if sticky is not None:
                self.sticky_yields += 1
            tied = [s for s in scored if s.eta_s - best_eta <= 1e-6]
            if len(tied) == 1:
                pick = tied[0]
            else:
                # Same fairness rule as least_load: exact ties rotate
                # instead of always favouring the first (local) row.
                pick = tied[self._round_robin_idx % len(tied)]
                self._round_robin_idx += 1
        if key:
            self._note_session_served(key, pick.backend.id)
        self._prefills.add(pick.backend.id, request, pick.parts["prefill"])
        self.eta_decisions += 1
        self.last_eta_decision = {
            "backend_id": pick.backend.id,
            "strategy": strategy,
            "eta_s": round(pick.eta_s, 3),
            "parts": {k: round(v, 3) for k, v in pick.parts.items() if v},
            "speed_source": pick.speed_source,
            "sticky": sticky_id,
            "candidates": {s.backend.id: round(s.eta_s, 3) for s in scored},
        }
        self.eta_history.append(
            {
                **self.last_eta_decision,
                "at_epoch_s": round(time.time(), 3),
                "prompt_tokens": estimate.prompt_tokens,
                "max_tokens": estimate.max_tokens,
                "inputs": {c.backend.id: decision_inputs(c) for c in inputs},
            }
        )
        return pick.backend

    def _session_served_by(self, key: str) -> str | None:
        with self._session_lock:
            return self._session_served.get(key)

    def _measured_session_prefix(self, key: str, backend_id: str) -> int | None:
        with self._session_lock:
            entry = self._session_prefix.get(key)
        if entry is None or entry[0] != backend_id:
            return None
        return entry[1]

    def note_session_usage(
        self, key: str, backend_id: str, prompt_tokens: int, cached_tokens: int
    ) -> None:
        """Record what the engine reported for one served turn of a session.

        After a turn the engine holds that turn's whole prompt, so the next
        turn's cached prefix on this node is this turn's engine
        ``prompt_tokens``. ``cached_tokens`` checks the claim: when this
        turn was itself predicted warm and the engine served under half the
        predicted prefix from cache, it is not keeping this conversation
        (eviction, a cache too small), and only what it really served is
        carried forward.
        """
        if not key or prompt_tokens <= 0:
            return
        cached = max(0, min(cached_tokens, prompt_tokens))
        with self._session_lock:
            previous = self._session_prefix.get(key)
            prefix = prompt_tokens
            if (
                previous is not None
                and previous[0] == backend_id
                and previous[1] > 0
                and cached * 2 < previous[1]
            ):
                prefix = cached
            self._session_prefix[key] = (backend_id, prefix)
            self._session_prefix.move_to_end(key)
            while len(self._session_prefix) > SESSION_SERVED_MAX:
                self._session_prefix.popitem(last=False)

    def _note_session_served(self, key: str, backend_id: str) -> None:
        with self._session_lock:
            self._session_served[key] = backend_id
            self._session_served.move_to_end(key)
            while len(self._session_served) > SESSION_SERVED_MAX:
                self._session_served.popitem(last=False)

    @property
    def mesh_coordinator_enabled(self) -> bool:
        return self.mesh_coordinator == "gateway" and self.agent_role == "gateway"

    @property
    def mesh_self_admission_enabled(self) -> bool:
        """True when this node enforces ``agent.max_concurrency`` locally."""
        return self.mesh_coordinator != "off"

    def set_peer_capacity(self, peer_capacity: dict[str, PeerCapacityView]) -> None:
        self._peer_capacity = dict(peer_capacity)

    def _peer_view_for_backend(self, backend: Backend) -> PeerCapacityView | None:
        if not backend.id.startswith("peer:"):
            return None
        agent_id = backend.id.removeprefix("peer:")
        return self._peer_capacity.get(agent_id)

    def _cap_for_backend(self, backend: Backend) -> int:
        return effective_backend_cap(
            backend,
            self.max_in_flight_per_backend,
            peer_view=self._peer_view_for_backend(backend),
            coordinator_enabled=self.mesh_coordinator_enabled,
        )

    def _under_cap(self, backend: Backend) -> bool:
        return backend_has_headroom(backend, self._cap_for_backend(backend))

    def _backend_at_cap(self, backend: Backend) -> bool:
        cap = self._cap_for_backend(backend)
        return cap > 0 and backend.in_flight >= cap

    def _apply_candidate_filters(
        self,
        candidates: list[Backend],
        *,
        exclude_ids: set[str] | None = None,
        prefer_provider: str | None = None,
        cloud_provider_allowlist: frozenset[str] | None = None,
    ) -> list[Backend]:
        if exclude_ids:
            candidates = [b for b in candidates if b.id not in exclude_ids]
        if prefer_provider:
            preferred = [b for b in candidates if b.provider == prefer_provider]
            if preferred:
                candidates = preferred
        if cloud_provider_allowlist:
            candidates = [
                b
                for b in candidates
                if not b.cloud_provider or b.cloud_provider in cloud_provider_allowlist
            ]
        return candidates

    def _online_pool_member_for_capability(
        self, model: str, required_capability: str
    ) -> str | None:
        """First pool allowlist member of ``required_capability`` online on mesh."""
        pools = self.resolver._pools_containing(model)
        if not pools:
            return None
        for group in self.resolver.groups:
            if not group.enabled or group.name not in pools:
                continue
            if not group.hosts or not group.models:
                continue
            for member in group.models:
                if model_capability(member) != required_capability:
                    continue
                for backend in self._backends:
                    if not backend.enabled:
                        continue
                    if not any(
                        self.resolver._host_matches(backend, ref) for ref in group.hosts
                    ):
                        continue
                    served = list(backend.health.models or [])
                    if self.resolver.resolve(
                        member,
                        backend,
                        served=served,
                        allow_group_overflow=False,
                        pool_literal=True,
                    ).matched:
                        return member
        return None

    def _select_capability_pool_fallback(
        self,
        model: str,
        required_capability: str | None,
        *,
        strategy: RoutingStrategy,
        shard_key: str | None,
        attempt: int,
        local_only: bool,
        exact_model_only: bool,
        prefer_provider: str | None,
        prefer_cloud: bool,
        exclude_ids: set[str] | None,
        cloud_provider_allowlist: frozenset[str] | None,
        extra_candidates: list[Backend] | None,
    ) -> Backend | None:
        """Last resort: route a pool-scoped name via an online same-cap member."""
        if (
            exact_model_only
            or local_only
            or not required_capability
            or not self.resolver.request_in_enabled_group(model)
        ):
            return None
        if model_capability(model) != required_capability:
            return None
        canonical = self._online_pool_member_for_capability(model, required_capability)
        if canonical is None:
            return None
        self._capability_fallbacks += 1
        if strategy == "local_spillover":
            picked = self._select_local_spillover_pooled(
                canonical,
                exclude_ids=exclude_ids,
                prefer_provider=prefer_provider,
                cloud_provider_allowlist=cloud_provider_allowlist,
                extra_candidates=extra_candidates,
            )
            if picked is not None:
                return picked
        return self.select_backend(
            canonical,
            strategy,
            shard_key=shard_key,
            attempt=attempt,
            prefer_provider=prefer_provider,
            prefer_cloud=prefer_cloud,
            exclude_ids=exclude_ids,
            cloud_provider_allowlist=cloud_provider_allowlist,
            extra_candidates=extra_candidates,
            required_capability=None,
        )

    def _select_local_spillover_pooled(
        self,
        model: str,
        *,
        exclude_ids: set[str] | None = None,
        prefer_provider: str | None = None,
        cloud_provider_allowlist: frozenset[str] | None = None,
        extra_candidates: list[Backend] | None = None,
        estimate: RequestEstimate | None = None,
    ) -> Backend | None:
        """``local_spillover`` for ``routing.model_pools`` requests.

        Literal matches (exact/alias on any mesh host) are preferred while
        they have headroom. When every literal remote peer is at its in-flight
        cap, pool overflow substitutes on local hosts (e.g. Gemma on macOS →
        Nemotron on Linux) become eligible — the mesh-wide pool contract, not
        only the phase-2 fallback when nothing serves the name at all.
        """
        literal, overflow = self._collect_literal_and_overflow(
            model, extra_candidates=extra_candidates
        )

        literal = self._apply_candidate_filters(
            literal,
            exclude_ids=exclude_ids,
            prefer_provider=prefer_provider,
            cloud_provider_allowlist=cloud_provider_allowlist,
        )
        overflow = self._apply_candidate_filters(
            overflow,
            exclude_ids=exclude_ids,
            prefer_provider=prefer_provider,
            cloud_provider_allowlist=cloud_provider_allowlist,
        )
        if not literal and not overflow:
            return None
        literal_fit = self._without_too_large(literal, model, estimate)
        overflow_fit = self._without_too_large(overflow, model, estimate)
        if literal_fit or overflow_fit:
            literal, overflow = literal_fit, overflow_fit

        literal_remotes = [b for b in literal if not b.local]
        if literal_remotes:
            remotes_with_headroom = [
                b for b in literal_remotes if not self._backend_at_cap(b)
            ]
            if remotes_with_headroom:
                return self._select_local_spillover(
                    literal,
                    prefer_remotes=not any(b.local for b in literal),
                )
            # Remote-only pool requests (e.g. Gemma on macOS) may overflow to
            # a local pool substitute when every literal peer is saturated.
            if not any(b.local for b in literal):
                local_subs = self._chat_pool_overflow_locals(model, overflow)
                if local_subs:
                    return min(local_subs, key=lambda b: b.in_flight)

        literal_locals = [b for b in literal if b.local]
        if literal_locals and not literal_remotes:
            # Local-only literal tier (e.g. Nemotron on the Linux gateway): spill
            # to remote pool chat substitutes when local is above the spillover
            # threshold or at its in-flight cap — mirrors Mac Gemma → Linux
            # Nemotron overflow.
            best_local = min(literal_locals, key=lambda b: b.in_flight)
            if (
                best_local.in_flight < self.spillover_max_local_in_flight
                and not self._backend_at_cap(best_local)
            ):
                return best_local
            remote_subs = self._chat_pool_overflow_remotes(model, overflow)
            if remote_subs:
                return min(remote_subs, key=lambda b: b.in_flight)
            return best_local

        if literal:
            return self._select_local_spillover(literal)
        return self._select_local_spillover(overflow)

    def _chat_pool_overflow_remotes(
        self, model: str, overflow: list[Backend]
    ) -> list[Backend]:
        """Remote pool-overflow rows that would invoke a chat-capable model."""
        out: list[Backend] = []
        for b in overflow:
            if b.local or self._backend_at_cap(b):
                continue
            upstream = self.resolver.upstream_model(
                model,
                b,
                pool_literal=self._pool_literal(model, exact_model_only=False),
            )
            if model_capability(upstream) == "chat":
                out.append(b)
        return out

    def _chat_pool_overflow_locals(
        self, model: str, overflow: list[Backend]
    ) -> list[Backend]:
        """Local pool-overflow rows that would invoke a chat-capable model."""
        out: list[Backend] = []
        pool_literal = self._pool_literal(model, exact_model_only=False)
        for b in overflow:
            if not b.local or self._backend_at_cap(b):
                continue
            upstream = self.resolver.upstream_model(
                model,
                b,
                pool_literal=pool_literal,
            )
            if model_capability(upstream) == "chat":
                out.append(b)
        return out

    def _select_local_spillover(
        self,
        candidates: list[Backend],
        *,
        prefer_remotes: bool = False,
    ) -> Backend | None:
        """Serve locally while under the in-flight threshold; above it,
        spill to a LAN peer only when the peer is genuinely less loaded."""
        local_pool = [b for b in candidates if b.local]
        remote_pool = [b for b in candidates if not b.local]
        if self.mesh_coordinator_enabled:
            return select_mesh_spillover(
                local_pool,
                remote_pool,
                local_threshold=self.spillover_max_local_in_flight,
                cap_for=self._cap_for_backend,
                prefer_remotes=prefer_remotes,
            )
        if not local_pool:
            if not remote_pool:
                return None
            return min(remote_pool, key=lambda b: b.in_flight)
        if prefer_remotes and remote_pool:
            return min(remote_pool, key=lambda b: b.in_flight)
        best_local = min(local_pool, key=lambda b: b.in_flight)
        if (
            best_local.in_flight < self.spillover_max_local_in_flight
            and not self._backend_at_cap(best_local)
        ):
            return best_local
        if not remote_pool:
            return best_local
        best_remote = min(remote_pool, key=lambda b: b.in_flight)
        if best_remote.in_flight < best_local.in_flight:
            return best_remote
        return best_local


def shard_index(shard_key: str, candidates: list[Backend]) -> int:
    """Map a shard key to an index into `candidates`.

    Numeric keys (plain batch indices, e.g. "0", "17") distribute evenly
    across the current candidate count via `index % N` — the shard count
    is inherently tied to the current worker count for a fixed-size batch,
    so there's no "stable across membership change" property to preserve.

    Non-numeric keys (session ids, connector keys) use rendezvous (HRW)
    hashing over each candidate's stable `.id`: the winner is whichever
    candidate scores highest for this key. Because each candidate's score
    depends only on `(shard_key, candidate.id)` and not on who else is in
    the list, adding or removing a candidate only changes the winner for
    keys that scored highest on the affected candidate — every other key's
    assignment is untouched. Plain `hash(key) % N` doesn't have this
    property: changing N remaps most keys to a different index even when
    the backend at that index had nothing to do with the change.
    """
    n = len(candidates)
    if n <= 1:
        return 0
    if shard_key.lstrip("-").isdigit():
        return int(shard_key) % n
    return max(range(n), key=lambda i: _hrw_score(shard_key, candidates[i].id))


def _hrw_score(shard_key: str, candidate_id: str) -> int:
    digest = hashlib.sha256(f"{shard_key}:{candidate_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big")
