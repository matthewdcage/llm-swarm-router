"""Machine + model profiles and the baseline benchmark — cluster ``profiles.py``.

State-aware routing item 1b. Each node benchmarks its *own* engines, stores
the result in ``profiles.json`` (state dir, never config.toml) and
advertises it: ``machine_profile`` in the heartbeat and a ``bench``
sub-object on each local ``model_state`` row. A fresh node is then scored on
measured numbers before it has served anything.

When a benchmark may run:

* explicitly — ``POST /netllm/v1/admin/bench`` / ``netllm bench``;
* automatically — only for models that are **already loaded**, when the
  engine has been idle for ``AUTO_BENCH_IDLE_S``, on AC power, at most once
  per settings fingerprint. Never force-loads a model: on a memory-tight Mac
  that evicts the resident one. ``allow_load`` (explicit only) is the one path
  that loads, and the only one that measures cold-load time.

Benchmark traffic goes straight to the engine (``netllm_discovery.bench``),
never through the pool, so it touches neither telemetry, ``routed_counts``,
nor the passive EWMAs.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

from netllm_core.capabilities import model_capability
from netllm_core.machine_profile import gather_machine_profile, on_ac_power
from netllm_core.model_profile import (
    BENCH_MAX_TOKENS,
    BENCH_RUNS,
    LONG_PROMPT_TOKENS,
    SHORT_PROMPT_TOKENS,
    ModelProfile,
    profile_from_runs,
    settings_fingerprint,
)
from netllm_core.model_state import ModelState
from netllm_core.models import Backend
from netllm_core.version import get_version
from netllm_discovery.bench import BenchError, run_stream_bench
from netllm_discovery.local import (
    _is_loopback_target,
    loopback_async_client,
    verifying_async_client,
)

logger = logging.getLogger(__name__)

__all__ = ["BenchRefused", "ProfilesMixin"]

AUTO_BENCH_INTERVAL_S = 60.0
AUTO_BENCH_IDLE_S = 30.0
# A model whose automatic benchmark failed is not retried for this long.
AUTO_BENCH_FAILURE_COOLDOWN_S = 3600.0
_AC_REFRESH_S = 60.0


class BenchRefused(RuntimeError):
    """The benchmark would break a rule (would load, wrong dialect, ...)."""


class ProfilesMixin:
    """Machine profile, fingerprints, benchmark runs, auto-bench loop."""

    # -- machine ---------------------------------------------------------

    def machine_profile_wire(self) -> dict[str, Any]:
        """Cached machine profile; battery state refreshed every minute."""
        now = time.monotonic()
        if self._machine_profile is None:
            self._machine_profile = gather_machine_profile()
            self._machine_ac_checked = now
        elif now - self._machine_ac_checked >= _AC_REFRESH_S:
            self._machine_profile.on_ac_power = on_ac_power()
            self._machine_ac_checked = now
        return self._machine_profile.to_wire()

    # -- fingerprints ----------------------------------------------------

    def _engine_for(self, backend: Backend, model: str) -> tuple[str, str]:
        state = self.pool.model_state.get(backend.id, model)
        engine = (state.engine if state and state.engine else "") or backend.provider
        version = state.engine_version if state else ""
        if not version:
            # A row made by passive samples before the next poll stamps it.
            known = self._engine_identity.get(backend.id)
            version = known.version if known else ""
        return engine, version

    def _quantization_for(self, backend: Backend, model: str) -> str:
        state = self.pool.model_state.get(backend.id, model)
        if state and state.quantization:
            return state.quantization
        known = self._engine_identity.get(backend.id)
        return known.quantization if known else ""

    def profile_settings(self, backend: Backend, model: str) -> dict[str, Any]:
        """Settings that change performance; any change → new fingerprint."""
        state = self.pool.model_state.get(backend.id, model)
        settings: dict[str, Any] = {
            "context_len": state.context_len if state else None,
            "max_concurrency": backend.max_concurrency,
            "api_format": backend.api_format,
            "base_url": backend.base_url,
        }
        # Only when the engine reports it: an unknown quantization must not
        # change the fingerprint of every profile that never had one.
        quantization = self._quantization_for(backend, model)
        if quantization:
            settings["quantization"] = quantization
        return settings

    def fingerprint_for(self, backend: Backend, model: str) -> str:
        engine, version = self._engine_for(backend, model)
        return settings_fingerprint(
            engine, version, model, self.profile_settings(backend, model)
        )

    def attach_bench_to_state(self) -> None:
        """Copy each local row's current profile onto ``state.bench``."""
        local = self.local_state_backend_ids()
        by_id = {b.id: b for b in self.pool.backends}
        for state in self.pool.model_state.all_rows():
            backend = by_id.get(state.backend_id)
            if backend is None or state.backend_id not in local:
                continue
            engine, _ = self._engine_for(backend, state.model)
            fingerprint = self.fingerprint_for(backend, state.model)
            # Settings changed (engine retuned): the passive EWMAs describe
            # the old settings, so they start over. The fingerprint rides
            # the heartbeat row, so peers forwarding here reset too.
            self.pool.model_state.note_settings(
                state.backend_id, state.model, fingerprint[:16]
            )
            prof = self.profiles.current(engine, state.model, fingerprint)
            state.bench = prof.to_bench_wire() if prof is not None else None

    # -- benchmark -------------------------------------------------------

    async def bench_model(
        self,
        backend: Backend,
        model: str,
        *,
        allow_load: bool = False,
        runs: int = BENCH_RUNS,
    ) -> ModelProfile:
        if backend.api_format != "openai":
            raise BenchRefused(f"{backend.id}: only OpenAI-format engines are benched")
        if backend.id not in self.local_state_backend_ids():
            raise BenchRefused(f"{backend.id}: only this node's own engines")
        state = self.pool.model_state.get(backend.id, model)
        cold = state is not None and state.loaded is False
        if cold and not allow_load:
            raise BenchRefused(
                f"{model} is not loaded on {backend.id}; pass allow_load to load it"
            )
        api_key = backend.resolve_api_key()
        factory = (
            loopback_async_client
            if _is_loopback_target(backend.base_url)
            else verifying_async_client
        )
        async with self._bench_lock, factory() as client:

            async def one(tokens: int) -> Any:
                return await run_stream_bench(
                    backend.base_url,
                    model,
                    client,
                    prompt_tokens=tokens,
                    max_tokens=BENCH_MAX_TOKENS,
                    api_key=api_key,
                    timeout_s=self.config.routing.upstream_read_timeout_s * 3,
                )

            warmup = await one(SHORT_PROMPT_TOKENS)
            short = [await one(SHORT_PROMPT_TOKENS) for _ in range(runs)]
            long = [await one(LONG_PROMPT_TOKENS) for _ in range(runs)]
        load_s = None
        if cold:
            steady = sorted(r.ttft_s for r in short)[len(short) // 2]
            load_s = max(0.0, warmup.ttft_s - steady)
        # The model is loaded now: re-read the engine build and its
        # quantization so the profile is fingerprinted with what ran, not
        # with what the last poll saw before the load.
        await self.poll_engine_states(only=backend.id)
        engine, version = self._engine_for(backend, model)
        settings = self.profile_settings(backend, model)
        profile = profile_from_runs(
            engine=engine,
            model=model,
            fingerprint=settings_fingerprint(engine, version, model, settings),
            short=short,
            long=long,
            load_s=load_s,
            backend_id=backend.id,
            engine_version=version,
            settings=settings,
            context_len=settings.get("context_len"),
            netllm_version=get_version(),
        )
        self.profiles.machine = self.machine_profile_wire()
        self.profiles.put(profile)
        # A successful bench proves the model loaded and answers.
        self.pool.model_state.apply_probe(
            backend.id,
            [
                ModelState(
                    backend_id=backend.id, model=model, engine=engine, loaded=True
                )
            ],
            authoritative=False,
        )
        self.attach_bench_to_state()
        return profile

    def bench_targets(
        self, model: str | None = None, *, all_models: bool = False
    ) -> list[tuple[Backend, str]]:
        """(backend, served model) pairs a bench request covers.

        Default: every *loaded* chat model on this node's engines.
        ``all_models``: every chat model in the catalog (loads them only if
        the caller also passes allow_load). ``model``: just that name, on
        every local engine that serves it.
        """
        local = self.local_state_backend_ids()
        out: list[tuple[Backend, str]] = []
        for b in self.pool.backends:
            if b.id not in local or not b.enabled or b.api_format != "openai":
                continue
            if model:
                if self.pool.resolver.serves(model, b, allow_group_overflow=False):
                    served = self.pool.resolver.upstream_model(model, b)
                    out.append((b, served or model))
                continue
            names = list(b.health.models) if all_models else []
            for st in self.pool.model_state.rows_for(b.id):
                if st.loaded and st.model not in names:
                    names.append(st.model)
            out.extend((b, n) for n in names if model_capability(n) == "chat")
        return out

    async def run_bench(
        self,
        *,
        model: str | None = None,
        all_models: bool = False,
        allow_load: bool = False,
    ) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        for backend, served in self.bench_targets(model, all_models=all_models):
            row: dict[str, Any] = {"backend_id": backend.id, "model": served}
            try:
                prof = await self.bench_model(backend, served, allow_load=allow_load)
            except (BenchRefused, BenchError) as exc:
                row["error"] = str(exc)
            else:
                row["engine"] = prof.engine
                row["profile"] = prof.to_bench_wire()
            results.append(row)
        return {"machine": self.machine_profile_wire(), "results": results}

    # -- automatic -------------------------------------------------------

    def _auto_bench_candidate(self) -> tuple[Backend, str] | None:
        if os.environ.get("NETLLM_AUTO_BENCH", "1") == "0":
            return None
        if self.machine_profile_wire().get("on_ac_power") is False:
            return None
        if time.monotonic() - self.pool.last_activity < AUTO_BENCH_IDLE_S:
            return None
        now = time.monotonic()
        local = self.local_state_backend_ids()
        for b in self.pool.backends:
            if (
                b.id not in local
                or not b.enabled
                or b.api_format != "openai"
                or b.in_flight
            ):
                continue
            for st in self.pool.model_state.rows_for(b.id):
                if st.loaded is not True or model_capability(st.model) != "chat":
                    continue
                if st.queue_depth:
                    continue
                if now - self._auto_bench_failed.get(st.key, -1e9) < (
                    AUTO_BENCH_FAILURE_COOLDOWN_S
                ):
                    continue
                engine, _ = self._engine_for(b, st.model)
                prof = self.profiles.current(
                    engine, st.model, self.fingerprint_for(b, st.model)
                )
                if prof is None or prof.stale:
                    return b, st.model
        return None

    async def auto_bench_once(self) -> ModelProfile | None:
        target = self._auto_bench_candidate()
        if target is None:
            return None
        backend, model = target
        started_activity = self.pool.last_activity
        try:
            prof = await self.bench_model(backend, model, allow_load=False)
        except (BenchRefused, BenchError) as exc:
            self._auto_bench_failed[(backend.id, model)] = time.monotonic()
            logger.info("auto-bench %s/%s skipped: %s", backend.id, model, exc)
            return None
        if self.pool.last_activity != started_activity:
            # Real traffic overlapped the run: the numbers measured a shared
            # engine. Mark stale so the next idle window re-measures.
            prof.stale = True
            self.profiles.put(prof)
            self.attach_bench_to_state()
        logger.info(
            "auto-bench %s %s: %.0f pp/s, %.0f tg/s",
            prof.engine,
            model,
            prof.prefill_tps_long or 0,
            prof.decode_tps or 0,
        )
        return prof

    async def _auto_bench_loop(self) -> None:
        while True:
            await asyncio.sleep(AUTO_BENCH_INTERVAL_S)
            try:
                await self.auto_bench_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("auto-bench loop error: %s", exc)
