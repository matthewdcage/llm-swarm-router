"""Per-(node, model) state — the routing primitive (state-aware routing, item 1).

One :class:`ModelState` per ``(backend_id, model)``: whether the model is
installed or loaded on that engine, its loaded context, measured speeds, the
engine's real queue and GPU pressure. Three writers feed it, each touching only
the fields it actually knows:

* engine probes (``netllm_discovery.engine_state``) — loaded/context/queue/GPU,
  and engine-side speed averages where the engine reports them (oMLX);
* passive measurement (:meth:`ModelStateStore.observe`) — speeds folded in
  from every proxied response the agent accounts for;
* peer heartbeats (:meth:`ModelStateStore.set_peer_rows`) — a peer's own local
  rows, re-keyed under ``peer:<agent_id>``.

Every field except the key is optional. ``None`` means "nobody told us", and
merges are field-by-field, so a probe that knows ``loaded`` but not speed can
never wipe a passive speed EWMA. Pure module: no network, no FastAPI.

Wire format (heartbeat ``model_state``)::

    {"v": 1, "rows": [{"backend_id": "omlx", "model": "...", "engine": "omlx",
                       "loaded": true, "decode_tps": 41.0, ...}]}

``v`` is a payload-local generation. A reader that sees a newer ``v`` reads the
fields it knows and ignores the rest; absent keys mean unknown.
"""

from __future__ import annotations

import math
import statistics
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from typing import Any

from netllm_core.usage_signals import UsageSignals

__all__ = [
    "EWMA_ALPHA",
    "MAX_MODEL_STATE_ROWS",
    "MODEL_STATE_WIRE_VERSION",
    "OVERHEAD_MAX_ESTIMATE",
    "PEER_REPORT_LAG_S",
    "PREFILL_SAMPLE_MIN_TOKENS",
    "ModelState",
    "ModelStateStore",
    "best_row_per_model",
    "normalize_model_state",
    "state_from_wire",
]

MODEL_STATE_WIRE_VERSION = 1
# Gossiped to every peer every heartbeat: bound it like MAX_PEER_PROVIDERS.
MAX_MODEL_STATE_ROWS = 64
# Same smoothing constant as Backend.latency_ema_ms (pool.mark_success).
EWMA_ALPHA = 0.2
# Passive samples shorter than this are dominated by timer noise.
_MIN_SECONDS_FOR_RATE = 0.02
# Mean concurrency (requests in flight on the backend, time-averaged over a
# request's lifetime) at or under which a sample counts as single-stream.
# Above it the sample was taken under contention: its per-request speed is
# depressed by sharing, so it feeds the parallelism estimate instead of the
# single-stream TTFT / prefill / decode EWMAs.
SINGLE_STREAM_MAX_CONCURRENCY = 1.25
# A TTFT this far above what prefill explains, on a row not known to be
# loaded (or far above the row's TTFT EWMA), is a model load, not prefill.
COLD_LOAD_MIN_EXCESS_S = 5.0
_COLD_LOAD_TTFT_RATIO = 4.0
# Prompts larger than this can legitimately take tens of seconds to
# prefill; only an explicit loaded=False classifies them as a load.
_COLD_LOAD_MAX_PROMPT = 4096
# Optimistic prefill rate for "what could prefill explain" (unknown row).
_COLD_LOAD_PREFILL_TPS = 1000.0
# A row's very first sample (nothing measured, not known loaded): after a
# router restart this is exactly when a model is most likely cold, and the
# rules above have nothing to compare against. Live: first requests to
# freshly restarted rows took 8.3 s (3.3k-token prompt) and 15.0 s (9.7k
# tokens), and both were filed as TTFT/prefill. So the first sample counts
# as a load when TTFT exceeds what a fast prefill could explain by this much,
# at any prompt size.
FRESH_ROW_LOAD_EXCESS_S = 3.0
_FRESH_ROW_PREFILL_TPS = 2000.0
# Decode samples need enough tokens to say anything: short completions on
# speculative/MTP engines decode far faster per token than long ones (live:
# a 20-token warm-up read 113 tok/s on an ~80 tok/s engine).
DECODE_SAMPLE_MIN_TOKENS = 64
# Prefill samples need this many *uncached* prompt tokens: a fixed
# per-request cost (~0.1–0.2 s) dominates short prefills, so 50 tokens in
# 0.2 s reads as 250 pp/s on a 1,500 pp/s engine. With an engine-reported
# cached prefix most requests prefill only the newest message, and those
# samples would otherwise drag the rate down.
PREFILL_SAMPLE_MIN_TOKENS = 256
# An engine-reported load shorter than this is not a load worth a cold
# penalty (some engines report a few ms for "already resident").
_REPORTED_LOAD_MIN_S = 0.5
# Engines that report every real load themselves. A slow first token from one
# of these is never guessed to be a load. Live: 261 s spent queueing behind
# another prompt was learned as load time and left a Mac mini that loads in
# 7-10 s with load_s = 44.
_LOAD_REPORTING_ENGINES = frozenset({"omlx"})
# Hidden prompt overhead (engine prompt_tokens minus the router's estimate)
# is learned only while the estimate is at most this large: past it, the
# chars/4 estimator's own error (±15 %) is as large as a typical hidden
# system prompt and would be learned as one.
OVERHEAD_MAX_ESTIMATE = 8192
# Effective parallelism by engine before anything is learned. Conservative
# on purpose: a configured or advertised cap (a peer row's max_concurrency
# = 8) says how many requests may be admitted, not how many run at full
# speed. Measured live: oMLX on Apple Silicon ran ~1.5-3.5 requests' worth
# of aggregate throughput, not 8. Also anchors the joint fit when samples
# can't separate the single-stream rate from parallelism.
PARALLEL_PRIOR: dict[str, float] = {
    "vllm": 8.0,
    "strata": 4.0,
    "basalt": 8.0,
    "omlx": 2.0,
}
# Joint (single-stream rate, parallelism) fit over this many recent samples.
FIT_WINDOW = 24
# Uncontended samples are the only ones that pin the single-stream rate
# apart from parallelism; keep the latest few past FIT_WINDOW so a long run
# of bursts can't age them out (until drift resets the window).
FIT_ANCHORS = 4
_FIT_GRID_STEP = 0.05
# Fast adaptation: this many consecutive samples more than DRIFT_RATIO off
# the pre-drift value (same direction) replace the EWMA with their median,
# so a retuned engine is learned in a few requests, not dozens.
DRIFT_RATIO = 2.0
DRIFT_SAMPLES = 3
# Never merged from another row (identity, or process-local tracking).
_LOCAL_ONLY_FIELDS = ("backend_id", "model", "drift", "fit_window", "served_mono")
# Engines whose agent reports every resident model. A peer that stops listing
# a model on one of these has unloaded it; on any other engine a missing row
# only means nobody could tell.
_RESIDENCY_REPORTING_ENGINES = frozenset({"ollama", "lmstudio", "omlx"})
# A heartbeat can be this old when it is read (the 10 s interval plus the
# peer's own 5 s engine poll). A model that answered us within it is loaded,
# whatever the older report says.
PEER_REPORT_LAG_S = 15.0
# Fields reset when an engine's settings fingerprint changes.
_PASSIVE_FIELDS = (
    "prefill_tps",
    "decode_tps",
    "ttft_ms",
    "load_s",
    "parallel_eff",
    "prompt_overhead",
    "prompt_overhead_uncached",
)

_INT_FIELDS = (
    "context_len",
    "queue_running",
    "queue_waiting",
    "gpu_free_mb",
    "samples",
    "output_tokens_ewma",
    "prompt_overhead",
    "prompt_overhead_uncached",
)
_FLOAT_FIELDS = (
    "prefill_tps",
    "decode_tps",
    "ttft_ms",
    "load_s",
    "gpu_busy",
    "engine_prefill_tps",
    "engine_decode_tps",
    "cache_hit_rate",
    "updated_epoch_s",
    "parallel_eff",
)
_BOOL_FIELDS = ("installed", "loaded")
_STR_FIELDS = (
    "backend_id",
    "model",
    "engine",
    "engine_version",
    "quantization",
    "source",
    "settings_fp",
)


@dataclass
class ModelState:
    """What one engine knows about one model, right now."""

    backend_id: str
    model: str
    # Serving source ("omlx", "ollama", "lmstudio", "vllm", "strata", ...):
    # the same weights on two engines are two different routing targets.
    engine: str = ""
    # Engine build (``"0.5.1"``, llama.cpp ``"b4567-abc123"``) and the weights'
    # quantization (``"Q4_K_M"``) when the engine reports them; ``""`` = it
    # cannot say. Both feed the settings fingerprint (``model_profile``).
    engine_version: str = ""
    quantization: str = ""
    installed: bool | None = True
    # Resident in memory. None = the engine cannot say.
    loaded: bool | None = None
    context_len: int | None = None
    # Passive EWMAs measured from proxied responses.
    prefill_tps: float | None = None
    decode_tps: float | None = None
    # Single-stream rates: only samples taken without contention feed these.
    ttft_ms: float | None = None
    load_s: float | None = None
    # Expected generated tokens (reasoning included: it is decoded too)
    # when the reply is not cut off by max_tokens. Truncated replies are a
    # lower bound, so they can raise this but never lower it.
    output_tokens_ewma: int | None = None
    # Hidden prompt the engine adds to every request (a system prompt or
    # template from its own per-model settings): EWMA of engine
    # prompt_tokens minus the router's payload estimate. Live oMLX: 3.3k and
    # 9.7k tokens on a ~10-token request. Counts toward context fit.
    prompt_overhead: int | None = None
    # The part of that overhead the engine actually prefills (not served
    # from its prefix cache): what it adds to a request's prefill time.
    prompt_overhead_uncached: int | None = None
    # Learned effective parallelism: how many requests this engine really
    # serves at once for this model (aggregate throughput / single-stream).
    # The configured max_concurrency is only a ceiling on it.
    parallel_eff: float | None = None
    # Engine-reported live averages (oMLX avg_prefill_tps / avg_generation_tps).
    engine_prefill_tps: float | None = None
    engine_decode_tps: float | None = None
    cache_hit_rate: float | None = None
    # The engine's real queue — not the router's in_flight counter.
    queue_running: int | None = None
    queue_waiting: int | None = None
    gpu_free_mb: int | None = None
    # 0..1: KV-cache usage (vLLM) or utilisation.
    gpu_busy: float | None = None
    samples: int = 0
    # Wall clock, for display ageing only (never freshness arithmetic).
    updated_epoch_s: float = 0.0
    source: str = ""
    # Item 1b baseline benchmark, kept apart from the live EWMAs.
    bench: dict[str, Any] | None = None
    # Engine settings fingerprint (item 1b) the passive EWMAs were measured
    # under; a change resets them.
    settings_fp: str = ""
    # Drift tracking per field: (pre-drift value, consecutive off samples).
    # Process-local; never merged or put on the wire.
    drift: dict[str, tuple[float, list[float]]] = field(
        default_factory=dict, repr=False, compare=False
    )
    # Recent (mean concurrency, per-request decode tok/s) samples behind the
    # joint fit of decode_tps and parallel_eff; local only.
    fit_window: list[tuple[float, float]] = field(
        default_factory=list, repr=False, compare=False
    )
    # Monotonic time of the last response this router got from it; local only.
    served_mono: float = field(default=0.0, repr=False, compare=False)

    @property
    def key(self) -> tuple[str, str]:
        return (self.backend_id, self.model)

    @property
    def queue_depth(self) -> int | None:
        if self.queue_running is None and self.queue_waiting is None:
            return None
        return (self.queue_running or 0) + (self.queue_waiting or 0)

    def merge(self, other: ModelState) -> None:
        """Copy every field ``other`` actually knows onto self."""
        for f in fields(self):
            if f.name in _LOCAL_ONLY_FIELDS or f.name in ("samples", "source"):
                continue
            value = getattr(other, f.name)
            if value is None or value == "":
                continue
            if f.name == "updated_epoch_s" and not value:
                continue
            setattr(self, f.name, value)
        self.samples = max(self.samples, other.samples)
        if other.source and other.source not in self.source.split("+"):
            self.source = "+".join(s for s in (self.source, other.source) if s)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in fields(self):
            if f.name in ("drift", "fit_window", "served_mono"):
                continue
            value = getattr(self, f.name)
            if value is None or value == "":
                continue
            if isinstance(value, float):
                value = round(
                    value, 3 if f.name in ("gpu_busy", "cache_hit_rate") else 1
                )
            out[f.name] = value
        return out


def _ewma(prev: float | None, sample: float) -> float:
    if prev is None or prev <= 0:
        return sample
    return (1 - EWMA_ALPHA) * prev + EWMA_ALPHA * sample


def _fold(state: ModelState, name: str, sample: float) -> None:
    """EWMA ``sample`` into ``state.<name>``, adapting fast to a real change.

    A run of DRIFT_SAMPLES consecutive samples each more than DRIFT_RATIO
    off the value the field had when the run began (all on the same side)
    replaces the EWMA with the run's median: a retuned engine at 80 tok/s
    must not take dozens of requests to climb out of a 9 tok/s history.
    A sample inside the band ends the run.
    """
    prev = getattr(state, name)
    if prev is None or prev <= 0:
        setattr(state, name, sample)
        state.drift.pop(name, None)
        return
    anchor, run = state.drift.get(name, (prev, []))
    high = sample > anchor * DRIFT_RATIO
    low = sample * DRIFT_RATIO < anchor
    if high or low:
        if run and (run[-1] > anchor) != high:
            run = []
        run = [*run, sample]
        if len(run) >= DRIFT_SAMPLES:
            setattr(state, name, statistics.median(run))
            state.drift.pop(name, None)
            return
        state.drift[name] = (anchor, run)
    else:
        state.drift.pop(name, None)
    setattr(state, name, _ewma(prev, sample))


class ModelStateStore:
    """All known :class:`ModelState` rows, keyed ``(backend_id, model)``.

    Lives on ``RouterPool`` beside the health cache so row pruning drops the
    matching state.
    """

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], ModelState] = {}
        # Router-measured round trip to a peer agent, ms (EWMA).
        self.rtt_ms: dict[str, float] = {}
        # Health probes run in worker threads (pool.refresh_stale_health via
        # asyncio.to_thread) and write RTT here, while the event loop prunes
        # and serialises the store. Every method takes this lock and every
        # read iterates a snapshot, so a thread inserting a key can never
        # raise "dictionary changed size during iteration" on a request.
        self._lock = threading.RLock()

    # -- reads -----------------------------------------------------------

    def get(self, backend_id: str, model: str) -> ModelState | None:
        with self._lock:
            return self._rows.get((backend_id, model))

    def rows_for(self, backend_id: str) -> list[ModelState]:
        with self._lock:
            return [r for (bid, _), r in self._rows.items() if bid == backend_id]

    def all_rows(self) -> list[ModelState]:
        with self._lock:
            return list(self._rows.values())

    def __len__(self) -> int:
        with self._lock:
            return len(self._rows)

    # -- writes ----------------------------------------------------------

    def upsert(self, state: ModelState) -> ModelState:
        with self._lock:
            existing = self._rows.get(state.key)
            if existing is None:
                if not state.updated_epoch_s:
                    state.updated_epoch_s = time.time()
                self._rows[state.key] = state
                return state
            existing.merge(state)
            existing.updated_epoch_s = state.updated_epoch_s or time.time()
            return existing

    def note_engine_identity(
        self, backend_id: str, version: str = "", quantization: str = ""
    ) -> None:
        """Stamp the engine's build (and engine-wide quantization) on every
        row of one backend, including rows that only passive samples made.
        Empty values change nothing; a quantization a row already has wins
        (per-model facts beat the engine-wide one).
        """
        if not version and not quantization:
            return
        with self._lock:
            for state in self.rows_for(backend_id):
                if version:
                    state.engine_version = version
                if quantization and not state.quantization:
                    state.quantization = quantization

    def apply_probe(
        self, backend_id: str, rows: Iterable[ModelState], *, authoritative: bool
    ) -> None:
        """Merge an engine probe for one backend.

        ``authoritative`` probes enumerate the engine's whole resident set
        (Ollama ``/api/ps``, LM Studio ``/api/v0/models``): a model they no
        longer list is no longer loaded. Partial probes only add facts.
        """
        with self._lock:
            seen: set[str] = set()
            for row in rows:
                row.backend_id = backend_id
                row.source = row.source or "probe"
                seen.add(row.model)
                self.upsert(row)
            if authoritative:
                for state in self.rows_for(backend_id):
                    if state.model not in seen and state.loaded:
                        state.loaded = False

    def observe(
        self,
        backend_id: str,
        model: str,
        *,
        latency_s: float,
        ttft_s: float | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        engine: str = "",
        concurrency: float = 1.0,
        usage: UsageSignals | None = None,
        estimated_prompt_tokens: int | None = None,
        max_tokens: int | None = None,
    ) -> ModelState:
        """Fold one proxied response into the passive EWMAs.

        ``concurrency`` is the backend's mean in-flight count over this
        request's lifetime (1.0 = it ran alone). Single-stream samples feed
        TTFT / prefill / decode; contended samples feed ``parallel_eff``
        instead, so sharing slowdowns are counted once (by the scorer's
        load model), not baked into the per-request speed as well.

        ``usage`` carries what the engine itself measured (load time,
        engine-side TTFT and rates, cached prefix, reasoning tokens). Exact
        signals win over wall-clock guesses: a reported load is the load
        (the cold-load heuristic is skipped and the load is subtracted
        before any TTFT sample), and engine rates replace timing-derived
        ones. Without them a cold load (TTFT far beyond what prefill
        explains on a row not known to be loaded) is guessed, recorded into
        ``load_s`` and kept out of every speed EWMA.

        ``estimated_prompt_tokens`` is the router's own estimate for the
        same request: the gap to the engine's ``prompt_tokens`` is the
        engine's hidden prompt overhead.
        """
        usage = usage or UsageSignals()
        with self._lock:
            state = self._rows.get((backend_id, model))
            if state is None:
                state = ModelState(backend_id=backend_id, model=model, engine=engine)
                self._rows[state.key] = state
            elif engine and not state.engine:
                state.engine = engine
            latency_s = max(0.0, float(latency_s))
            concurrency = max(1.0, float(concurrency or 1.0))
            prompt_total = max(0, usage.prompt_tokens_total or prompt_tokens)
            cached = (
                min(usage.cached_tokens, prompt_total)
                if usage.cached_tokens is not None
                else None
            )
            uncached_prompt = prompt_total - (cached or 0)

            if usage.load_s is not None or usage.ttft_s is not None:
                # Exact: the engine says whether (and how long) it loaded.
                # One that times its own first token but mentions no load
                # did not load: oMLX leaves the field out at 1 s or less.
                loaded_s = usage.load_s or 0.0
                load_s = loaded_s if loaded_s >= _REPORTED_LOAD_MIN_S else None
                first_token_s = usage.ttft_s
                if first_token_s is None and ttft_s is not None:
                    first_token_s = max(0.0, ttft_s - loaded_s)
                usable = True
            elif state.engine in _LOAD_REPORTING_ENGINES:
                # It would have reported a load, so this response is missing
                # its timings (an aborted stream). The wait could be queueing
                # or prefill: it says nothing, least of all "a load".
                loaded_s = 0.0
                load_s = first_token_s = None
                usable = True
            else:
                loaded_s = 0.0
                load_s = _cold_load_s(state, ttft_s, uncached_prompt)
                first_token_s = usage.ttft_s if usage.ttft_s is not None else ttft_s
                # A guessed load leaves TTFT unexplained: keep it out of
                # every speed.
                usable = load_s is None
            if load_s is not None:
                state.load_s = _ewma(state.load_s, load_s)
            if usable:
                if concurrency <= SINGLE_STREAM_MAX_CONCURRENCY:
                    _fold_first_token(
                        state,
                        first_token_s,
                        uncached_prompt,
                        # An engine rate over a partly cached prompt may
                        # count the cached tokens; only trust it when
                        # nothing was cached.
                        usage.prefill_tps if not cached else None,
                    )
                rate = usage.decode_tps
                if rate is None:
                    rate = _wall_decode_rate(
                        latency_s - loaded_s,
                        None if ttft_s is None else max(0.0, ttft_s - loaded_s),
                        usage.ttft_s,
                        prompt_total,
                        completion_tokens,
                    )
                _add_decode_sample(state, rate, completion_tokens, concurrency)
            _fold_prompt_overhead(
                state,
                prompt_total,
                estimated_prompt_tokens,
                cached,
                # A load that also emptied the prefix cache. oMLX's paged
                # SSD cache can survive one (live Mac mini: 3,322 cached on
                # the call that loaded); the MBP's did not (0 cached).
                cache_cold=load_s is not None and not cached,
            )
            _fold_output_tokens(state, completion_tokens, usage, max_tokens)
            # A request that succeeded proves the model is installed, and (at
            # least for now) resident.
            state.installed = True
            state.loaded = True
            state.served_mono = time.monotonic()
            state.samples += 1
            state.updated_epoch_s = time.time()
            if "passive" not in state.source.split("+"):
                state.source = "+".join(s for s in (state.source, "passive") if s)
            return state

    def note_settings(self, backend_id: str, model: str, fingerprint: str) -> bool:
        """Record the engine settings fingerprint for a row; a change drops
        the passive EWMAs measured under the old settings. True if reset."""
        if not fingerprint:
            return False
        with self._lock:
            state = self._rows.get((backend_id, model))
            if state is None:
                return False
            changed = bool(state.settings_fp) and state.settings_fp != fingerprint
            if changed:
                _reset_passive(state)
            state.settings_fp = fingerprint
            return changed

    def observe_rtt(self, backend_id: str, rtt_ms: float) -> None:
        with self._lock:
            if rtt_ms < 0 or math.isnan(rtt_ms):
                return
            self.rtt_ms[backend_id] = _ewma(self.rtt_ms.get(backend_id), float(rtt_ms))

    def set_peer_rows(self, backend_id: str, rows: Iterable[ModelState]) -> None:
        """Replace a peer's heartbeat-reported rows.

        The peer is the authority for its own engines; our *passive*
        observations of forwards to it are kept on the same key as a
        fallback (an older peer sends no rows at all). Kept speeds are still
        true of an unloaded model; "loaded" is not. Live: a MacBook had
        unloaded its model 18 minutes earlier, the row still said loaded,
        and it was sent two requests that each waited out a reload.
        """
        with self._lock:
            incoming = best_row_per_model(rows)
            for state in self.rows_for(backend_id):
                if state.model in incoming:
                    continue
                if "passive" not in state.source:
                    del self._rows[state.key]
                    continue
                state.queue_running = state.queue_waiting = None
                if state.engine in _RESIDENCY_REPORTING_ENGINES and not _just_served(
                    state
                ):
                    state.loaded = False
            for model, original in incoming.items():
                # Copy: the PeerRecord keeps its own list, and passive
                # observations must never write into a peer's report.
                row = replace(
                    original,
                    backend_id=backend_id,
                    source="peer",
                    drift={},
                    fit_window=[],
                )
                existing = self._rows.get((backend_id, model))
                if (
                    existing is not None
                    and row.settings_fp
                    and existing.settings_fp
                    and row.settings_fp != existing.settings_fp
                ):
                    # The peer's engine was retuned: what we measured of
                    # forwards to it describes the old settings.
                    _reset_passive(existing)
                if existing is not None and "passive" in existing.source:
                    if row.loaded is False and _just_served(existing):
                        row.loaded = True
                    existing.merge(row)
                    continue
                self._rows[(backend_id, model)] = row

    def rtt_snapshot(self) -> dict[str, float]:
        with self._lock:
            return dict(self.rtt_ms)

    def prune(self, keep_backend_ids: set[str]) -> None:
        with self._lock:
            for key in [k for k in self._rows if k[0] not in keep_backend_ids]:
                del self._rows[key]
            for bid in [b for b in self.rtt_ms if b not in keep_backend_ids]:
                del self.rtt_ms[bid]

    # -- wire ------------------------------------------------------------

    def to_wire(self, backend_ids: set[str]) -> dict[str, Any]:
        """Heartbeat block for this node's *local* rows only (no echo)."""
        with self._lock:
            rows = [r for r in self._rows.values() if r.backend_id in backend_ids]
            rows.sort(key=lambda r: (not r.loaded, r.backend_id, r.model))
            return {
                "v": MODEL_STATE_WIRE_VERSION,
                "rows": [r.to_wire() for r in rows[:MAX_MODEL_STATE_ROWS]],
            }


def _coerce_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out if out >= 0 else None


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out) or out < 0:
        return None
    return out


def _coerce_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def state_from_wire(raw: Any) -> ModelState | None:
    """One wire row → ModelState, or None when it has no usable key."""
    if not isinstance(raw, dict):
        return None
    model = str(raw.get("model", "") or "").strip()
    if not model:
        return None
    state = ModelState(backend_id=str(raw.get("backend_id", "") or ""), model=model)
    for name in _STR_FIELDS:
        if name in ("backend_id", "model"):
            continue
        value = raw.get(name)
        if isinstance(value, str):
            setattr(state, name, value[:64])
    for name in _BOOL_FIELDS:
        if name in raw:
            setattr(state, name, _coerce_bool(raw.get(name)))
    for name in _INT_FIELDS:
        coerced = _coerce_int(raw.get(name))
        if name == "samples":
            state.samples = coerced or 0
        else:
            setattr(state, name, coerced)
    for name in _FLOAT_FIELDS:
        coerced = _coerce_float(raw.get(name))
        if name == "updated_epoch_s":
            state.updated_epoch_s = coerced or 0.0
        else:
            setattr(state, name, coerced)
    if state.gpu_busy is not None:
        state.gpu_busy = min(1.0, state.gpu_busy)
    if state.cache_hit_rate is not None:
        state.cache_hit_rate = min(1.0, state.cache_hit_rate)
    bench = raw.get("bench")
    if isinstance(bench, dict):
        state.bench = {
            k: v
            for k, v in bench.items()
            if isinstance(k, str) and isinstance(v, (int, float, str, bool))
        }
    return state


def normalize_model_state(raw: Any) -> list[ModelState]:
    """Coerce a heartbeat's ``model_state`` block into rows.

    Wire data from another build: a string, a bare list, nulls, negative
    numbers, a newer ``v``, or too many rows. Absent or unreadable means
    "this peer told us nothing" — ``[]``, never an exception.
    """
    if isinstance(raw, dict):
        rows = raw.get("rows")
    elif isinstance(raw, list):
        rows = raw
    else:
        return []
    if not isinstance(rows, list):
        return []
    out: list[ModelState] = []
    seen: set[tuple[str, str]] = set()
    for entry in rows:
        state = state_from_wire(entry)
        if state is None or state.key in seen:
            continue
        seen.add(state.key)
        out.append(state)
        if len(out) >= MAX_MODEL_STATE_ROWS:
            break
    return out


def _row_rank(row: ModelState) -> tuple[int, int, float]:
    loaded = 0 if row.loaded else (1 if row.loaded is None else 2)
    queue = row.queue_depth if row.queue_depth is not None else 1_000
    speed = -(row.decode_tps or row.engine_decode_tps or 0.0)
    return (loaded, queue, speed)


def best_row_per_model(rows: Iterable[ModelState]) -> dict[str, ModelState]:
    """One row per served model id: the engine the peer itself would pick.

    A peer with oMLX and Ollama both serving one model reports two rows; it
    routes to its best engine locally, so that row is the one to score.
    """
    best: dict[str, ModelState] = {}
    for row in rows:
        current = best.get(row.model)
        if current is None or _row_rank(row) < _row_rank(current):
            best[row.model] = row
    return best


def _just_served(state: ModelState) -> bool:
    return (
        state.served_mono > 0
        and time.monotonic() - state.served_mono < PEER_REPORT_LAG_S
    )


def _reset_passive(state: ModelState) -> None:
    for name in _PASSIVE_FIELDS:
        setattr(state, name, None)
    state.drift.clear()
    state.fit_window = []
    state.samples = 0
    state.source = "+".join(p for p in state.source.split("+") if p != "passive")


def _cold_load_s(
    state: ModelState, ttft_s: float | None, prompt_tokens: int
) -> float | None:
    """Seconds of model load hidden in this TTFT, or None for a normal one."""
    if ttft_s is None or ttft_s <= 0:
        return None
    if state.samples == 0 and state.loaded is not True:
        excess = ttft_s - max(0, prompt_tokens) / _FRESH_ROW_PREFILL_TPS
        return excess if excess >= FRESH_ROW_LOAD_EXCESS_S else None
    if prompt_tokens > _COLD_LOAD_MAX_PROMPT and state.loaded is not False:
        return None
    prefill_tps = state.prefill_tps or _COLD_LOAD_PREFILL_TPS
    excess = ttft_s - max(0, prompt_tokens) / prefill_tps
    if excess < COLD_LOAD_MIN_EXCESS_S:
        return None
    far_above_ewma = (
        state.ttft_ms is not None
        and ttft_s * 1000.0 > _COLD_LOAD_TTFT_RATIO * state.ttft_ms
    )
    if state.loaded is True and not far_above_ewma:
        return None
    return excess


def _fold_first_token(
    state: ModelState,
    ttft_s: float | None,
    uncached_prompt: int,
    reported_prefill_tps: float | None = None,
) -> None:
    """TTFT / prefill from a single-stream sample (under contention TTFT
    includes queueing, so those samples never feed these).

    ``uncached_prompt`` is what the engine actually had to prefill: the
    prompt minus any prefix it served from cache.
    """
    if ttft_s is None or ttft_s < 0:
        return
    _fold(state, "ttft_ms", ttft_s * 1000.0)
    if uncached_prompt < PREFILL_SAMPLE_MIN_TOKENS:
        return
    if reported_prefill_tps:
        _fold(state, "prefill_tps", reported_prefill_tps)
    elif ttft_s > _MIN_SECONDS_FOR_RATE:
        _fold(state, "prefill_tps", uncached_prompt / ttft_s)


def _wall_decode_rate(
    latency_s: float,
    ttft_s: float | None,
    engine_ttft_s: float | None,
    prompt_tokens: int,
    completion_tokens: int,
) -> float | None:
    """Per-request decode tok/s from wall-clock timing, load excluded.

    Streaming: everything after the first token. Non-streaming: total
    latency minus the engine's TTFT when it reports one, else total latency
    only when the prompt can't dominate it.
    """
    if completion_tokens <= 0:
        return None
    if ttft_s is not None and ttft_s >= 0:
        gen_s = latency_s - ttft_s
    elif engine_ttft_s is not None:
        gen_s = latency_s - engine_ttft_s
    elif prompt_tokens <= completion_tokens:
        gen_s = latency_s
    else:
        return None
    if gen_s <= _MIN_SECONDS_FOR_RATE:
        return None
    return completion_tokens / gen_s


def _add_decode_sample(
    state: ModelState,
    rate: float | None,
    completion_tokens: int,
    concurrency: float,
) -> None:
    """Record one (concurrency, per-request decode rate) sample and refit.

    Single-stream and contended samples both count. Under steady contention
    there may be no uncontended sample at all (live: every burst request
    ran at mean in-flight > 1.25, so a single 20-token warm-up froze the
    single-stream rate and parallel_eff came out 6.4 / 5.7 against a real
    ~1.6 / ~3.5). The fit uses every sample instead (:func:`_fit`). An
    engine-reported per-request rate is still a contended sample when the
    request shared the engine: it feeds the same fit, just more precisely.
    """
    if completion_tokens < DECODE_SAMPLE_MIN_TOKENS:
        return
    if rate is None or rate <= 0:
        return
    window = state.fit_window
    if state.decode_tps and _drifted(state, concurrency, rate):
        # The engine changed (retune, other load): forget the old regime.
        window[:] = window[-(DRIFT_SAMPLES - 1) :]
    window.append((concurrency, rate))
    if len(window) > FIT_WINDOW:
        anchors = [
            s for s in window[:-FIT_WINDOW] if s[0] <= SINGLE_STREAM_MAX_CONCURRENCY
        ][-FIT_ANCHORS:]
        window[:] = anchors + window[-FIT_WINDOW:]
    decode, parallel = _fit(window, PARALLEL_PRIOR.get(state.engine))
    state.decode_tps = decode
    if parallel is not None:
        state.parallel_eff = parallel


def _ewma_tokens(prev: int | None, sample: float) -> int:
    """EWMA for token counts, where 0 is a real value (not "unknown")."""
    if prev is None:
        return int(round(sample))
    return int(round((1 - EWMA_ALPHA) * prev + EWMA_ALPHA * sample))


def _fold_prompt_overhead(
    state: ModelState,
    prompt_total: int,
    estimated: int | None,
    cached: int | None,
    *,
    cache_cold: bool,
) -> None:
    """Learn the engine's hidden prompt from (engine count − estimate).

    The hidden prompt sits at the front of the rendered prompt, so the
    cached part of it is ``min(cached, overhead)``. A load that emptied the
    prefix cache says nothing about the steady-state uncached overhead
    (live MBP: 0 of 9,663 cached on the first call after an 8.4 s load,
    9,659 on the next), so that sample only updates the total.
    """
    if estimated is None or prompt_total <= 0 or estimated > OVERHEAD_MAX_ESTIMATE:
        return
    overhead = max(0, prompt_total - max(0, estimated))
    state.prompt_overhead = _ewma_tokens(state.prompt_overhead, overhead)
    if cache_cold:
        return
    uncached = overhead if cached is None else max(0, overhead - cached)
    state.prompt_overhead_uncached = _ewma_tokens(
        state.prompt_overhead_uncached, uncached
    )


def _fold_output_tokens(
    state: ModelState,
    completion_tokens: int,
    usage: UsageSignals,
    max_tokens: int | None,
) -> None:
    """Expected output length, reasoning included.

    A reply cut off by max_tokens (finish_reason "length", completion at
    the cap, or a thinking model that spent every token reasoning: live,
    20 of 20 completion tokens were reasoning) only says the model wanted
    *at least* that many: it may raise the EWMA, never lower it. Otherwise
    a client that probes with max_tokens=20 would teach the scorer that
    this model answers in 20 tokens.
    """
    generated = completion_tokens
    reasoning = usage.reasoning_tokens or 0
    if reasoning > completion_tokens:
        # Engines that count reasoning apart from completion_tokens.
        generated = completion_tokens + reasoning
    if generated <= 0:
        return
    truncated = bool(usage.truncated) or (
        bool(max_tokens) and completion_tokens >= (max_tokens or 0)
    )
    if reasoning and reasoning >= generated:
        truncated = True
    if truncated and (
        state.output_tokens_ewma is None or generated <= state.output_tokens_ewma
    ):
        # A lower bound below what we expect (or with nothing to compare
        # to: the scorer's default prior stays) teaches nothing.
        return
    state.output_tokens_ewma = int(
        round(_ewma(state.output_tokens_ewma, float(generated)))
    )


def _drifted(state: ModelState, concurrency: float, rate: float) -> bool:
    """True when this and the previous DRIFT_SAMPLES-1 samples all imply a
    single-stream rate more than DRIFT_RATIO off the current fit, on the
    same side."""
    current = state.decode_tps or 0.0
    if current <= 0:
        return False
    recent = [*state.fit_window[-(DRIFT_SAMPLES - 1) :], (concurrency, rate)]
    if len(recent) < DRIFT_SAMPLES:
        return False
    parallel = state.parallel_eff
    if parallel is None and any(c > SINGLE_STREAM_MAX_CONCURRENCY for c, _ in recent):
        # A contended rate only implies a single-stream one once P is
        # known. Assuming P = 1 made the first contended run look like a
        # 3x speedup and dropped the one uncontended sample that pinned r1.
        return False
    parallel = parallel or 1.0
    implied = [r * max(1.0, c / parallel) for c, r in recent]
    return all(v > current * DRIFT_RATIO for v in implied) or all(
        v * DRIFT_RATIO < current for v in implied
    )


def _fit(
    window: list[tuple[float, float]], prior: float | None = None
) -> tuple[float, float | None]:
    """Fit ``rate = r1 · min(1, P / c)`` to (c, rate) samples (log space).

    Returns ``(r1, P)``; ``P`` is None when no sample was contended (no
    information about parallelism). P is searched on [1, max c]: it can't
    exceed the concurrency it was learned from. When the samples can't
    separate r1 from P (every sample above P, so only the aggregate r1·P is
    identifiable), the tie is broken at ``prior`` (the engine's
    parallelism prior) clamped into the indistinguishable range, else at
    its geometric middle: the aggregate, which is what bursts are scored
    on, is right either way.
    """
    logs = [(c, math.log(r)) for c, r in window if r > 0]
    if not logs:
        return window[-1][1], None
    max_c = max(c for c, _ in logs)
    if max_c <= SINGLE_STREAM_MAX_CONCURRENCY:
        return math.exp(sum(lr for _, lr in logs) / len(logs)), None
    steps = int((max_c - 1.0) / _FIT_GRID_STEP) + 1
    results: list[tuple[float, float, float]] = []
    for i in range(steps + 1):
        p = min(max_c, 1.0 + i * _FIT_GRID_STEP)
        shifted = [lr + math.log(max(1.0, c / p)) for c, lr in logs]
        log_r1 = sum(shifted) / len(shifted)
        resid = sum((lr - log_r1 - min(0.0, math.log(p / c))) ** 2 for c, lr in logs)
        results.append((resid, p, log_r1))
    best = min(r for r, _, _ in results)
    tied = [(p, lr1) for r, p, lr1 in results if r <= best + 1e-9 + 1e-6 * best]
    lo, hi = tied[0][0], tied[-1][0]
    # Indistinguishable: the engine prior when it falls in the range (the
    # best guess there is), else the range's geometric middle. The
    # aggregate r1*P, which bursts are scored on, is the same either way.
    target = min(hi, max(lo, prior)) if prior else math.sqrt(lo * hi)
    p, log_r1 = min(tied, key=lambda t: abs(math.log(t[0] / target)))
    return math.exp(log_r1), p
