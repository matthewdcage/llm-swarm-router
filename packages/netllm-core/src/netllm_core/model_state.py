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

__all__ = [
    "EWMA_ALPHA",
    "MAX_MODEL_STATE_ROWS",
    "MODEL_STATE_WIRE_VERSION",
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
# Passive samples shorter than this are dominated by timer noise; a 2-token
# completion cannot tell you a decode rate.
_MIN_TOKENS_FOR_RATE = 8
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
# Fast adaptation: this many consecutive samples more than DRIFT_RATIO off
# the pre-drift value (same direction) replace the EWMA with their median,
# so a retuned engine is learned in a few requests, not dozens.
DRIFT_RATIO = 2.0
DRIFT_SAMPLES = 3
# Never merged from another row (identity, or process-local tracking).
_LOCAL_ONLY_FIELDS = ("backend_id", "model", "drift", "parallel_acc")
# Fields reset when an engine's settings fingerprint changes.
_PASSIVE_FIELDS = (
    "prefill_tps",
    "decode_tps",
    "ttft_ms",
    "load_s",
    "parallel_eff",
)

_INT_FIELDS = (
    "context_len",
    "queue_running",
    "queue_waiting",
    "gpu_free_mb",
    "samples",
    "output_tokens_ewma",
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
    engine_version: str = ""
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
    output_tokens_ewma: int | None = None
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
    # parallel_eff accumulators (EWMA of c·S1, EWMA of latency); local only.
    parallel_acc: tuple[float, float] | None = field(
        default=None, repr=False, compare=False
    )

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
            if f.name in ("drift", "parallel_acc"):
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
    ) -> ModelState:
        """Fold one proxied response into the passive EWMAs.

        ``concurrency`` is the backend's mean in-flight count over this
        request's lifetime (1.0 = it ran alone). Single-stream samples feed
        TTFT / prefill / decode; contended samples feed ``parallel_eff``
        instead, so sharing slowdowns are counted once (by the scorer's
        load model), not baked into the per-request speed as well.

        A cold load (TTFT far beyond what prefill explains on a row not
        known to be loaded) is recorded into ``load_s`` and kept out of
        every speed EWMA.
        """
        with self._lock:
            state = self._rows.get((backend_id, model))
            if state is None:
                state = ModelState(backend_id=backend_id, model=model, engine=engine)
                self._rows[state.key] = state
            elif engine and not state.engine:
                state.engine = engine
            latency_s = max(0.0, float(latency_s))
            concurrency = max(1.0, float(concurrency or 1.0))
            load_s = _cold_load_s(state, ttft_s, prompt_tokens)
            if load_s is not None:
                state.load_s = _ewma(state.load_s, load_s)
            elif concurrency <= SINGLE_STREAM_MAX_CONCURRENCY:
                _fold_single_stream(
                    state, latency_s, ttft_s, prompt_tokens, completion_tokens
                )
            else:
                _fold_contended(
                    state,
                    latency_s,
                    ttft_s,
                    prompt_tokens,
                    completion_tokens,
                    concurrency,
                )
            if completion_tokens > 0:
                state.output_tokens_ewma = int(
                    round(_ewma(state.output_tokens_ewma, float(completion_tokens)))
                )
            # A request that succeeded proves the model is installed, and (at
            # least for now) resident.
            state.installed = True
            state.loaded = True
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
        fallback (an older peer sends no rows at all).
        """
        with self._lock:
            incoming = best_row_per_model(rows)
            for state in self.rows_for(backend_id):
                if state.model not in incoming and "passive" not in state.source:
                    del self._rows[state.key]
            for model, original in incoming.items():
                # Copy: the PeerRecord keeps its own list, and passive
                # observations must never write into a peer's report.
                row = replace(
                    original,
                    backend_id=backend_id,
                    source="peer",
                    drift={},
                    parallel_acc=None,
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


def _reset_passive(state: ModelState) -> None:
    for name in _PASSIVE_FIELDS:
        setattr(state, name, None)
    state.drift.clear()
    state.parallel_acc = None
    state.samples = 0
    state.source = "+".join(p for p in state.source.split("+") if p != "passive")


def _cold_load_s(
    state: ModelState, ttft_s: float | None, prompt_tokens: int
) -> float | None:
    """Seconds of model load hidden in this TTFT, or None for a normal one."""
    if ttft_s is None or ttft_s <= 0:
        return None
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


def _fold_single_stream(
    state: ModelState,
    latency_s: float,
    ttft_s: float | None,
    prompt_tokens: int,
    completion_tokens: int,
) -> None:
    if ttft_s is not None and ttft_s >= 0:
        _fold(state, "ttft_ms", ttft_s * 1000.0)
        if prompt_tokens >= _MIN_TOKENS_FOR_RATE and ttft_s > _MIN_SECONDS_FOR_RATE:
            _fold(state, "prefill_tps", prompt_tokens / ttft_s)
        gen_s = latency_s - ttft_s
        if completion_tokens >= _MIN_TOKENS_FOR_RATE and gen_s > _MIN_SECONDS_FOR_RATE:
            _fold(state, "decode_tps", completion_tokens / gen_s)
    elif (
        completion_tokens >= _MIN_TOKENS_FOR_RATE
        and latency_s > _MIN_SECONDS_FOR_RATE
        and prompt_tokens <= completion_tokens
    ):
        _fold(state, "decode_tps", completion_tokens / latency_s)


def _fold_contended(
    state: ModelState,
    latency_s: float,
    ttft_s: float | None,
    prompt_tokens: int,
    completion_tokens: int,
    concurrency: float,
) -> None:
    """Learn effective parallelism from a sample taken under contention.

    Processor-sharing model: with P effective slots and c requests sharing
    the engine, a request takes S1 · max(1, c / P), where S1 is its
    single-stream service time, so P ≈ c · S1 / latency.

    Per-sample ratios are biased when the engine queues internally (the
    router counts queued requests as in flight): early finishers look
    highly parallel, late ones serial. So P is a ratio of averages,
    EWMA(c · S1) / EWMA(latency), which weights each request by its
    duration and tracks the engine's real aggregate throughput (live: an
    MBP burst of 6 spread over 2.5–8.5 s was ~1.8× single-stream, not the
    ~3× a mean of per-sample ratios gave).
    """
    if completion_tokens < _MIN_TOKENS_FOR_RATE or latency_s <= _MIN_SECONDS_FOR_RATE:
        return
    if state.decode_tps is None:
        # No single-stream sample yet: bootstrap from this one, undoing the
        # sharing with a conservative guess at the slots in use.
        gen_s = latency_s - (ttft_s or 0.0)
        if gen_s > _MIN_SECONDS_FOR_RATE:
            slots = min(concurrency, state.parallel_eff or 1.0)
            state.decode_tps = completion_tokens / gen_s * concurrency / slots
        return
    if state.ttft_ms is not None:
        first_s = state.ttft_ms / 1000.0
    elif state.prefill_tps:
        first_s = prompt_tokens / state.prefill_tps
    else:
        first_s = 0.0
    single_s = first_s + completion_tokens / state.decode_tps
    # Clamp the sample's work to [latency, c · latency]: it cannot show more
    # parallelism than was in use, or less than serial.
    work = min(concurrency * latency_s, max(latency_s, concurrency * single_s))
    if state.parallel_acc is None:
        num, den = work, latency_s
    else:
        num = _ewma(state.parallel_acc[0], work)
        den = _ewma(state.parallel_acc[1], latency_s)
    state.parallel_acc = (num, den)
    state.parallel_eff = max(1.0, num / den)
