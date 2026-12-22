"""Backend discovery, pool refresh and upstream construction (plan §1).

Cluster ``backends.py``: the local provider scan (TTL-cached), the peer
merge, the health-metric publish, and the OpenAI/anthropic upstream client
construction with the peer loop-guard headers.

``scan_local_providers`` is imported *here*, which is what tests patch:
``patch("netllm_agent.service.backends.scan_local_providers")``.

[Seam S1] ``_update_health_metrics`` lives here rather than in ``status.py``.
It is a write sink, its callers are this module, the engine and the proxy
surfaces, and it had no caller inside ``status.py`` at all — leaving it there
was the sole cause of the ``backends.py`` ⇄ ``status.py`` cycle the AST
dependency graph found (dependency-graph.md §1.4).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from netllm_core.mesh_capacity import PeerCapacityView
from netllm_core.models import (
    DEFAULT_SOURCE_ID,
    HOPS_HEADER,
    LOCAL_ONLY_HEADER,
    SESSION_HEADER,
    SOURCE_HEADER,
    Backend,
)
from netllm_core.session_affinity import SESSION_KEY_MAX_LEN
from netllm_core.source_identity import resolve_source
from netllm_discovery.engine_identity import probe_engine_identity
from netllm_discovery.engine_state import AUTHORITATIVE_PROVIDERS, poll_engine_state
from netllm_discovery.local import (
    _is_loopback_target,
    loopback_async_client,
    scan_local_providers,
    scan_results_to_backends,
    verifying_async_client,
)
from netllm_discovery.strata import (
    StrataCapacityError,
    StrataLoadError,
    ensure_strata_loaded,
)
from netllm_sdk_openai.client import OpenAIUpstream
from netllm_sdk_openai.errors import OpenAIUpstreamError

from netllm_agent.metrics import BACKEND_HEALTH, BACKEND_IN_FLIGHT

from .cloud import LEGACY_CLOUD_BACKEND_IDS

logger = logging.getLogger(__name__)

__all__ = ["BackendsMixin", "scan_local_providers"]


class BackendsMixin:
    """Discovery, pool refresh, health publish and upstream clients."""

    async def _revalidate_local_scan(self) -> None:
        async with self._local_scan_lock:
            if (
                self._local_scan_cache is not None
                and time.monotonic() - self._local_scan_at < self._local_scan_ttl_s
            ):
                return
            try:
                local = await self._scan_local_backends()
            except Exception as exc:
                logger.debug("background provider scan failed: %s", exc)
                return
            self._local_scan_cache = local
            self._local_scan_at = time.monotonic()

    async def refresh_background_state(self, *, include_health: bool = True) -> None:
        """One pass of the background state loop (every ENGINE_POLL_S).

        Everything here used to run on the request path: peer address
        selection (blocking probes per peer URL, on the event loop) and
        stale health probes (inline in selection). Now requests only read
        what this keeps fresh. Each step is isolated so one slow or failing
        step does not starve the others.
        """
        steps: tuple[tuple[str, Any], ...] = (
            ("engine state", self.poll_engine_states),
        )
        if include_health:
            steps += (
                ("peer routes", self._refresh_peer_routes),
                ("health", self._refresh_stale_health),
            )
        for name, step in steps:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("background %s refresh failed: %s", name, exc)

    async def _refresh_peer_routes(self) -> None:
        if self.config.routing.allow_remote:
            await asyncio.to_thread(self.swarm.refresh_peer_routing_if_stale)

    async def _refresh_stale_health(self) -> None:
        """Probe rows whose cached health is missing or past its TTL
        (local, cloud and peer), so selection never has to."""
        await self.warm_peer_health()
        await asyncio.to_thread(self.pool.refresh_stale_health)

    async def warm_peer_health(self) -> None:
        """Probe peers that have never been probed (or are due) in the
        background, so a heartbeating peer never sits in "unknown" and
        selection finds its health already cached instead of paying a sync
        probe — or skipping it. Live (2026-12-09): a reachable, heartbeating
        MacBook Pro showed ``unknown`` / ``last_check: null`` for 20+ min
        after a gateway restart and served none of 6 concurrent requests.
        Non-forced: fresh cache entries are left alone (``health_ttl_s``).
        """
        if not self.config.routing.allow_remote:
            return
        self.pool.merge_backends(self.swarm.peer_agent_backends())
        await asyncio.to_thread(self.pool.refresh_peer_health)

    async def refresh_local_backends(
        self,
        *,
        persist_provider_urls: bool = False,
        config_path: Path | None = None,
        force_scan: bool = False,
    ) -> list[Backend]:
        """Merge local providers + LAN peers into the pool.

        The provider port scan (with its 1-token diagnose probes) is
        TTL-cached — it used to run on every proxied request. Peer rows
        are always re-merged so heartbeat updates apply immediately.
        """

        def _cached_scan() -> list[Backend] | None:
            if force_scan or persist_provider_urls:
                return None
            if self._local_scan_cache is None:
                return None
            if time.monotonic() - self._local_scan_at >= self._local_scan_ttl_s:
                return None
            return self._local_scan_cache

        local = _cached_scan()
        if (
            local is None
            and self._background_state
            and self._local_scan_cache is not None
            and not (force_scan or persist_provider_urls)
        ):
            # Stale-while-revalidate: once the background state loop runs,
            # a request never waits on the provider scan (its 1-token
            # diagnose probes took 10 s+ on the first request after a quiet
            # period). Serve the last scan; refresh it off the request path,
            # one refresh at a time. Kept request-driven, not periodic,
            # because the scan sends inference to the engines.
            local = self._local_scan_cache
            if not self._local_scan_lock.locked():
                self._spawn_background(self._revalidate_local_scan())
        if local is None:
            async with self._local_scan_lock:
                # Another waiter may have refreshed while we queued.
                local = _cached_scan()
                if local is None:
                    local = await self._scan_local_backends(
                        persist_provider_urls=persist_provider_urls,
                        config_path=config_path,
                    )
                    self._local_scan_cache = local
                    self._local_scan_at = time.monotonic()
        if self.config.routing.allow_remote:
            if not self._background_state and self.swarm.peers:
                # Without the background loop (tests, one-shot CLI paths)
                # keep the old inline refresh, but never on the event loop:
                # it is a series of blocking HTTP probes per peer address.
                await asyncio.to_thread(self.swarm.refresh_peer_routing_if_stale)
            remote = self.swarm.peer_agent_backends()
        else:
            remote = []
        self.pool.merge_backends(local + remote)
        peer_capacity = {
            p.agent_id: PeerCapacityView(
                max_concurrency=max(0, p.max_concurrency),
                spillover_max_local_in_flight=max(
                    0, p.peer_spillover_max_local_in_flight
                ),
                max_in_flight_per_backend=max(0, p.peer_max_in_flight_per_backend),
            )
            for p in self.swarm.peers.values()
            if p.agent_id != self.config.agent.agent_id
        }
        self.pool.set_peer_capacity(peer_capacity)
        self._ingest_peer_model_state()
        # The registry is authoritative for peers: rows for peers it no
        # longer tracks must not linger in the pool.
        self.pool.prune_peer_rows({b.base_url for b in remote})
        # `local` is authoritative for every non-peer, non-cloud row: it is
        # the current scan *plus* a synthesised row per enabled
        # [[routing.backends]] override. Anything else in the pool came
        # from a config that no longer exists (a removed override, a
        # provider dropped from discovery.providers) and must not stay
        # routable until restart. An enabled-but-unreachable override still
        # has a row in `local`, so a failed probe never prunes it.
        self.pool.prune_local_rows({b.base_url for b in local})
        self._update_health_metrics()
        return local

    async def _scan_local_backends(
        self,
        *,
        persist_provider_urls: bool,
        config_path: Path | None,
    ) -> list[Backend]:
        from netllm_core.models import update_config_file
        from netllm_discovery.local import merge_discovered_provider_urls

        results = await scan_local_providers(self.config)
        if persist_provider_urls and config_path is not None:
            before = dict(self.config.discovery.provider_urls)
            merge_discovered_provider_urls(self.config, results)
            if self.config.discovery.provider_urls != before:
                # The file, not self.config: a rescan must not revert edits
                # macOS Settings or the CLI saved since this agent started,
                # nor persist runtime-only values (config_file_base).
                update_config_file(
                    config_path,
                    self.config,
                    lambda target: merge_discovered_provider_urls(target, results),
                )
        local = scan_results_to_backends(
            results,
            agent_id=self.config.agent.agent_id,
            local=True,
            config=self.config,
        )
        for override in self.config.routing.backends:
            if not override.enabled:
                continue
            key = override.resolve_api_key()
            found = False
            for b in local:
                if b.base_url.rstrip("/") == override.base_url.rstrip("/"):
                    b.api_key = key
                    b.api_format = override.resolved_api_format()
                    b.max_concurrency = override.max_concurrency
                    found = True
            if not found:
                local.append(
                    Backend(
                        id=override.base_url,
                        base_url=override.base_url.rstrip("/"),
                        provider=override.provider,
                        api_format=override.resolved_api_format(),
                        api_key=key,
                        enabled=True,
                        local=override.local,
                        agent_id=self.config.agent.agent_id,
                        max_concurrency=override.max_concurrency,
                    )
                )
        return local

    async def ensure_backend_ready(self, backend: Backend) -> None:
        """Provider-specific pre-proxy steps (Strata load-on-request)."""
        if backend.provider != "strata" or not self.config.routing.strata_auto_load:
            return
        if backend.health.engine_loaded is True:
            return
        api_key = backend.resolve_api_key() or None
        try:
            async with loopback_async_client() as client:
                await ensure_strata_loaded(backend.base_url, client, api_key=api_key)
        except StrataCapacityError as exc:
            raise OpenAIUpstreamError(str(exc), status_code=503) from exc
        except StrataLoadError as exc:
            raise OpenAIUpstreamError(str(exc), status_code=502) from exc
        if backend.health is not None:
            backend.health.engine_loaded = True

    def _ingest_peer_model_state(self) -> None:
        """Hand heartbeat-reported peer state + RTT to the pool's store."""
        store = self.pool.model_state
        for peer in self.swarm.peers.values():
            if peer.agent_id == self.config.agent.agent_id:
                continue
            bid = f"peer:{peer.agent_id}"
            if peer.model_state is not None:
                store.set_peer_rows(bid, peer.model_state)
            if peer.rtt_ms > 0:
                store.observe_rtt(bid, peer.rtt_ms)
                # Consumed: the registry re-measures every refresh interval,
                # and folding the same sample in twice would skew the EWMA.
                peer.rtt_ms = 0.0

    def local_state_backend_ids(self) -> set[str]:
        """Rows whose model state this node owns and advertises.

        Local engines only: peer rows are someone else's report (re-gossiping
        them would echo state around the mesh) and cloud rows have no engine.
        """
        return {
            b.id
            for b in self.pool.backends
            if b.local and not b.cloud_provider and not b.id.startswith("peer:")
        }

    async def poll_engine_states(self, only: str | None = None) -> int:
        """One read-only probe pass over local engines into ``pool.model_state``.

        Returns the number of backends that answered. Never triggers
        inference (engine_state module contract). Failures leave the store
        untouched: "no answer" is not "nothing loaded". ``only`` limits the
        pass to one backend id and re-reads its engine build at once (the
        bench uses it so a freshly loaded model's quantization is known
        before the profile is fingerprinted).

        The engine build (version, engine-wide quantization) is probed on a
        slow clock (``EngineIdentityCache``), not on every pass, and a failed
        probe keeps the last known build.
        """
        rows = [
            b
            for b in self.pool.backends
            if b.enabled
            and b.id in self.local_state_backend_ids()
            and (only is None or b.id == only)
        ]
        if not rows:
            return 0
        answered = 0
        async with (
            loopback_async_client() as local_client,
            verifying_async_client() as remote_client,
        ):
            for b in rows:
                client = (
                    local_client if _is_loopback_target(b.base_url) else remote_client
                )
                try:
                    states = await poll_engine_state(
                        b.provider,
                        b.base_url,
                        client,
                        api_key=b.resolve_api_key(),
                    )
                except Exception as exc:  # defensive: a parser bug must not
                    logger.debug("engine state poll %s failed: %s", b.id, exc)
                    states = None
                if states is not None:
                    answered += 1
                    self.pool.model_state.apply_probe(
                        b.id,
                        states,
                        authoritative=b.provider in AUTHORITATIVE_PROVIDERS,
                    )
                await self._refresh_engine_identity(b, client, force=only is not None)
        return answered

    async def _refresh_engine_identity(
        self, b: Backend, client: Any, *, force: bool = False
    ) -> None:
        """Probe (when due) and stamp one backend's engine build on its rows.

        Never raises or blocks the poll for long: the probe has a short
        timeout and is skipped until the cache says it is due. Rows made
        later by passive samples pick the build up here on the next pass.
        """
        cache = self._engine_identity
        try:
            if force or cache.due(b.id, b.base_url):
                ident = await probe_engine_identity(
                    b.provider, b.base_url, client, api_key=b.resolve_api_key()
                )
                cache.record(b.id, b.base_url, ident)
            ident = cache.get(b.id)
            if ident:
                self.pool.model_state.note_engine_identity(
                    b.id, ident.version, ident.quantization
                )
        except Exception as exc:  # defensive: identity is best-effort
            logger.debug("engine identity %s failed: %s", b.id, exc)

    def invalidate_local_scan_cache(self) -> None:
        """Drop the TTL-cached provider scan.

        [Seam S4] ``core.apply_config`` used to assign
        ``self._local_scan_cache = None`` directly — a reach-in from the
        constructor module into this module's private cache
        (dependency-graph.md §1.5). Same effect, named entry point.
        """
        self._local_scan_cache = None

    def _update_health_metrics(self) -> None:
        """Publish the router's current belief. Never probes.

        This runs from refresh_local_backends() — i.e. on every proxied
        request — and again in the finally of every attempt. Calling
        is_healthy() here issued blocking sync HTTP probes on the event loop
        whenever a cache entry was stale, stalling every concurrent request
        (F-03). It also refreshed the cache as a side effect, so
        any_health_stale() was almost always False by the time selection ran
        and _offload_if_probing never fired — the guard existed but had been
        pre-empted. Probing belongs to the offloaded selection path and to
        the explicit refresh routes (status?probe=1/probe_peers=1, doctor).
        """
        for b in self.pool.backends:
            healthy = 1 if self.pool.cached_online(b) else 0
            BACKEND_HEALTH.labels(backend=b.base_url, provider=b.provider).set(healthy)
            BACKEND_IN_FLIGHT.labels(backend=b.base_url).set(b.in_flight)

    def _peer_forward_headers(
        self, backend: Backend, incoming: Mapping[str, str] | None = None
    ) -> dict[str, str] | None:
        """Loop guard: agent-hop forwards must terminate at the peer.

        Without this header a peer running a distributing strategy
        (round_robin, least_load, ...) could bounce the request back,
        ping-ponging it across the mesh. The hop counter is a second
        line of defense should the local-only header ever be dropped.

        The resolved source id also rides along (F-47) so per-source
        telemetry on the serving peer attributes mesh traffic to the real
        caller instead of "default". Attribution-only: the receiving peer
        re-resolves the header itself, and resolve_source never grants a
        secret-gated identity from a bare header — only a virtual key
        carrying the correct secret does.
        """
        if backend.id.startswith("peer:"):
            hdrs = self._normalize_headers(incoming)
            hops = self._incoming_hops(hdrs)
            out = {
                LOCAL_ONLY_HEADER: "1",
                HOPS_HEADER: str(hops + 1),
            }
            resolved = resolve_source(headers=hdrs, sources=self.config.routing.sources)
            if resolved.id != DEFAULT_SOURCE_ID:
                out[SOURCE_HEADER] = resolved.id
            session = hdrs.get(SESSION_HEADER, "")
            if session:
                # Item 3: same conversation key on the terminating peer, so
                # it sticks to the same local engine (older peers ignore it).
                out[SESSION_HEADER] = session[:SESSION_KEY_MAX_LEN]
            return out
        return None

    def _upstream_api_key(self, backend: Backend) -> str:
        """API key for an upstream call; peer forwards authenticate with
        the cluster token so token-enforcing peers accept mesh traffic."""
        key = backend.resolve_api_key()
        if key:
            return key
        if backend.id.startswith("peer:") and self.config.swarm.cluster_token:
            return self.config.swarm.cluster_token
        return "netllm-local"

    def _openai_upstream(
        self, backend: Backend, headers: Mapping[str, str] | None
    ) -> OpenAIUpstream:
        fwd = self._peer_forward_headers(backend, headers)
        api_key = self._upstream_api_key(backend)
        if backend.id in LEGACY_CLOUD_BACKEND_IDS:
            # Request-scoped row: its key may have come from this caller's
            # headers, so the client must not outlive the request in the
            # shared cache (F-04).
            return OpenAIUpstream(
                backend.base_url,
                api_key=api_key,
                default_headers=fwd,
                connect_timeout=self.config.routing.upstream_connect_timeout_s,
                read_timeout=self.config.routing.upstream_read_timeout_s,
            )
        cache_key = (
            backend.base_url,
            api_key,
            tuple(sorted((fwd or {}).items())),
        )
        client = self._upstream_cache.get(cache_key)
        if client is None:
            if len(self._upstream_cache) > 64:
                self._upstream_cache.clear()
            client = OpenAIUpstream(
                backend.base_url,
                api_key=api_key,
                default_headers=fwd,
                connect_timeout=self.config.routing.upstream_connect_timeout_s,
                read_timeout=self.config.routing.upstream_read_timeout_s,
            )
            self._upstream_cache[cache_key] = client
        return client

    def _anthropic_upstream_headers(
        self, backend: Backend, headers: Mapping[str, str]
    ) -> dict[str, str]:
        """[D13] Default headers for an anthropic-format upstream call.

        The OpenAI upstream constructor has always attached the peer
        loop-guard headers (``_peer_forward_headers``); the anthropic-format
        arm never did, so a ``peer:`` row that happened to be anthropic
        would be forwarded *without* ``x-netllm-local-only`` and without an
        incremented hop count — the receiving peer would consider itself
        free to re-distribute, and the request could ping-pong across the
        mesh. Nothing constructs such a row today (peers are discovered as
        openai-format agents), which is why this was latent rather than
        broken; attaching them here is defensive, and costs a dict merge.

        The guard headers win the merge on purpose: they are the router's
        own routing control plane, not caller pass-through.
        """
        return {
            **self._anthropic_default_headers(headers),
            **(self._peer_forward_headers(backend, headers) or {}),
        }
