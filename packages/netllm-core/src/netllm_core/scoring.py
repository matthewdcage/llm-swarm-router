"""One scoring function: estimated finish time (state-aware routing item 2).

Pure: no I/O, no clock, no pool mutation. Given the candidates that survived
the hard filters (exclude_ids, allowlists, caps, mesh coordinator) and a
cheap estimate of the request, return the candidate expected to *finish*
first::

    eta_s = rtt_s                       # 0 for local rows
          + queue_wait_s                # ahead / parallel × service_s
          + cold_penalty_s              # load time if the model is unloaded
          + uncached_prompt / prefill_tps
                                        # payload estimate + the engine's
                                        # uncached hidden prompt, minus the
                                        # cached prefix (item 3)
          + expected_output / decode_tps
          + bias_s                      # strategy preset (remote bias)
          + substitute_penalty_s        # pool-overflow substitutes only

Unknown speeds take the median of the known candidates, else priors, so
with no state at all the score collapses to queue depth + RTT + bias —
load-aware, like ``least_load``.

Speed precedence per candidate (first known wins):

1. passive EWMA with ≥ ``MIN_PASSIVE_SAMPLES`` samples (what we measured)
2. engine-reported live averages (oMLX ``avg_*_tps``)
3. this node's baseline benchmark, current fingerprint
4. stale benchmark (engine/settings changed since)
5. passive EWMA with fewer samples
6. median of the other candidates for this request
7. priors

("Size-scaled from the same machine + engine" sits between 5 and 6 in the
plan; it needs model parameter counts, which item 4's identity work adds.)
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from netllm_core.model_state import PARALLEL_PRIOR, ModelState
from netllm_core.models import Backend

__all__ = [
    "COLD_LOAD_PRIOR_S",
    "DECODE_PRIOR_TPS",
    "ETA_STRATEGIES",
    "PREFILL_PRIOR_TPS",
    "STICKY_LOAD_FACTOR",
    "STICKY_RATIO",
    "STICKY_SLACK_S",
    "ScoreCandidate",
    "ScoredCandidate",
    "RequestEstimate",
    "decision_inputs",
    "effective_parallel",
    "estimate_request",
    "filter_fit",
    "prompt_overhead",
    "remote_bias_s",
    "resolve_speeds",
    "candidate_load",
    "score_candidates",
    "sticky_eligible",
]

PREFILL_PRIOR_TPS = 300.0
DECODE_PRIOR_TPS = 25.0
COLD_LOAD_PRIOR_S = 20.0
DEFAULT_EXPECTED_OUTPUT = 256
OUTPUT_EWMA_HEADROOM = 1.5
MIN_PASSIVE_SAMPLES = 5
SUBSTITUTE_PENALTY_S = 30.0
# Item 3 hysteresis: keep the sticky node while
# eta_sticky <= eta_best × STICKY_RATIO + STICKY_SLACK_S.
STICKY_RATIO = 1.5
STICKY_SLACK_S = 2.0
# Bounded-load cap on the sticky node: at most ceil(c × fair share) slots.
STICKY_LOAD_FACTOR = 1.25
# Above this prompt size the long-prompt benchmark rate is the better guide
# (prefill throughput is not linear in length).
LONG_PROMPT_THRESHOLD = 1024
CHARS_PER_TOKEN = 4

# Strategies the scorer replaces under ``routing.scoring = "eta"``. The rest
# (round_robin, failover, batch_shard) keep their ordering contract and only
# gain the context-fit / installed filter.
ETA_STRATEGIES: frozenset[str] = frozenset(
    {"auto", "least_load", "latency_weighted", "local_spillover", "local_first"}
)
_REMOTE_BIAS_S: Mapping[str, float] = {
    "local_spillover": 1.5,
    "local_first": 60.0,
}
# Engine parallelism prior when the row declares no max_concurrency.
# Effective parallelism before anything is learned: see
# model_state.PARALLEL_PRIOR (shared with the passive fit).
_PARALLEL_PRIOR: Mapping[str, float] = PARALLEL_PRIOR


@dataclass(frozen=True)
class RequestEstimate:
    """What the scorer needs to know about a request, computed once."""

    prompt_tokens: int = 0
    max_tokens: int | None = None
    # Item 3: tokens the sticky node is expected to have cached already.
    cached_prefix_tokens: int = 0
    session_key: str = ""
    # True when cached_prefix_tokens is the engine's own count from this
    # conversation's previous turn on the sticky node (engine tokens, hidden
    # prompt included) rather than the router's chars/4 guess of the
    # earlier messages.
    cached_prefix_measured: bool = False


# Chat-template framing per message (role markers, separators), in chars.
_MESSAGE_OVERHEAD_CHARS = 16
# Tool schemas are rendered into the prompt, but far more compactly than
# their JSON (keys repeat, quotes and braces are cheap tokens); counting
# them in full overstated agent prompts and dropped nodes that fit.
_TOOL_SCHEMA_WEIGHT = 0.5
# A context check on a 4-chars/token guess: only drop a node when the
# estimate exceeds its context by this margin.
FIT_TOLERANCE = 1.15


def _text_len(value: Any) -> int:
    """Characters of *text* in a prompt field: string content, text parts,
    tool-call arguments and tool results. Keys, roles, ids and JSON
    punctuation are not counted (they cost far fewer tokens than chars/4)."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, str):
        return len(value)
    if isinstance(value, (int, float)):
        return 0
    if isinstance(value, Mapping):
        total = 0
        for key in ("content", "text", "input", "output", "arguments", "thinking"):
            total += _text_len(value.get(key))
        fn = value.get("function")
        if isinstance(fn, Mapping):
            total += _text_len(fn.get("arguments"))
        total += _text_len(value.get("tool_calls"))
        if "role" in value:
            total += _MESSAGE_OVERHEAD_CHARS
        return total
    if isinstance(value, (list, tuple)):
        return sum(_text_len(item) for item in value)
    return 0


def _tools_len(value: Any) -> int:
    if not value:
        return 0
    try:
        compact = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), default=str
        )
    except (TypeError, ValueError):
        return 0
    return int(len(compact) * _TOOL_SCHEMA_WEIGHT)


def estimate_request(payload: Mapping[str, Any] | None) -> RequestEstimate:
    """Cheap prompt-size estimate (≈ 4 chars/token; no tokenizer)."""
    if not isinstance(payload, Mapping):
        return RequestEstimate()
    chars = 0
    for key in ("messages", "input", "prompt", "system", "instructions"):
        chars += _text_len(payload.get(key))
    chars += _tools_len(payload.get("tools"))
    max_tokens = None
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            max_tokens = value
            break
    return RequestEstimate(
        prompt_tokens=chars // CHARS_PER_TOKEN, max_tokens=max_tokens
    )


@dataclass
class ScoreCandidate:
    """One backend as the scorer sees it."""

    backend: Backend
    # Rows for the served model on this backend (a peer row may stand for
    # several engines; the best one is taken).
    states: list[ModelState] = field(default_factory=list)
    rtt_ms: float = 0.0
    substitute: bool = False
    # This router's own requests here that finished so recently that the
    # reported engine queue may still count them.
    own_finished: int = 0
    # Seconds until this backend has read the prompts this router already
    # sent it (prefill_line.PrefillLines).
    prefill_wait_s: float = 0.0


@dataclass
class ScoredCandidate:
    backend: Backend
    eta_s: float
    parts: dict[str, float]
    speed_source: str


@dataclass(frozen=True)
class _Speeds:
    prefill_tps: float | None
    decode_tps: float | None
    load_s: float | None
    source: str


def _bench_num(bench: Mapping[str, Any] | None, key: str) -> float | None:
    if not bench:
        return None
    value = bench.get(key)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def resolve_speeds(state: ModelState | None, prompt_tokens: int = 0) -> _Speeds:
    """Walk the precedence ladder for one (backend, model) row."""
    if state is None:
        return _Speeds(None, None, None, "none")
    bench = state.bench or {}
    bench_stale = bool(bench.get("stale"))
    bench_prefill = (
        _bench_num(
            bench,
            "prefill_tps_long"
            if prompt_tokens >= LONG_PROMPT_THRESHOLD
            else "prefill_tps_short",
        )
        or _bench_num(bench, "prefill_tps_long")
        or _bench_num(bench, "prefill_tps_short")
    )
    bench_decode = _bench_num(bench, "decode_tps")
    load_s = state.load_s or _bench_num(bench, "load_s")

    ladder: list[tuple[str, float | None, float | None]] = []
    if state.samples >= MIN_PASSIVE_SAMPLES:
        ladder.append(("passive", state.prefill_tps, state.decode_tps))
    ladder.append(("engine", state.engine_prefill_tps, state.engine_decode_tps))
    if not bench_stale:
        ladder.append(("bench", bench_prefill, bench_decode))
    else:
        ladder.append(("bench-stale", bench_prefill, bench_decode))
    if 0 < state.samples < MIN_PASSIVE_SAMPLES:
        ladder.append(("passive-few", state.prefill_tps, state.decode_tps))

    prefill = decode = None
    sources: list[str] = []
    for name, p, d in ladder:
        if prefill is None and p:
            prefill = p
            sources.append(name)
        if decode is None and d:
            decode = d
            if name not in sources:
                sources.append(name)
        if prefill is not None and decode is not None:
            break
    return _Speeds(prefill, decode, load_s, "+".join(sources) or "none")


def _best_state(cand: ScoreCandidate) -> ModelState | None:
    if not cand.states:
        return None
    # Loaded rows first (no cold penalty), then the fastest known decode.
    return sorted(
        cand.states,
        key=lambda s: (
            s.loaded is not True,
            -(s.decode_tps or s.engine_decode_tps or 0),
        ),
    )[0]


def expected_output(states: Sequence[ModelState], max_tokens: int | None) -> int:
    ewmas = [s.output_tokens_ewma for s in states if s.output_tokens_ewma]
    guess = (
        int(OUTPUT_EWMA_HEADROOM * statistics.median(ewmas))
        if ewmas
        else DEFAULT_EXPECTED_OUTPUT
    )
    if max_tokens:
        guess = min(guess, max_tokens)
    return max(1, guess)


def _fits(cand: ScoreCandidate, need_tokens: int) -> bool:
    ctx = [s.context_len for s in cand.states if s.context_len]
    return not ctx or max(ctx) * FIT_TOLERANCE >= need_tokens


def prompt_overhead(state: ModelState | None) -> tuple[int, int]:
    """``(total, uncached)`` hidden prompt tokens this engine adds.

    Uncached falls back to the total until the engine has shown how much of
    it its prefix cache serves.
    """
    if state is None or not state.prompt_overhead:
        return 0, 0
    total = state.prompt_overhead
    uncached = state.prompt_overhead_uncached
    return total, total if uncached is None else min(total, uncached)


def _installed(cand: ScoreCandidate) -> bool:
    # Rows exist only for models that were probed loaded or served, so a
    # missing row is not evidence of absence (the catalog decided
    # candidacy). Only an explicit installed=False on every row excludes.
    return not cand.states or any(s.installed is not False for s in cand.states)


def filter_fit(
    candidates: Sequence[ScoreCandidate], estimate: RequestEstimate
) -> list[ScoreCandidate]:
    """Drop context misfits and explicitly-uninstalled rows.

    If that would drop everyone, keep everyone: a guess about the prompt
    size must never turn a servable request into a 404.
    """
    all_states = [s for c in candidates for s in c.states]
    need = estimate.prompt_tokens + expected_output(all_states, estimate.max_tokens)
    # The engine's hidden prompt occupies context too (live: oMLX added
    # 9.7k tokens to a 10-token request).
    kept = [
        c
        for c in candidates
        if _installed(c) and _fits(c, need + prompt_overhead(_best_state(c))[0])
    ]
    return kept or list(candidates)


def remote_bias_s(strategy: str) -> float:
    return _REMOTE_BIAS_S.get(strategy, 0.0)


def effective_parallel(cand: ScoreCandidate) -> float:
    """Requests this candidate really serves at once for this model.

    Learned ``parallel_eff`` (passive samples under contention) first, else
    the engine prior; the configured/advertised ``max_concurrency`` is only
    a ceiling, never the estimate.
    """
    state = _best_state(cand)
    learned = state.parallel_eff if state is not None else None
    if learned and learned > 0:
        parallel = learned
    else:
        engine = (state.engine if state is not None else "") or cand.backend.provider
        parallel = _PARALLEL_PRIOR.get(engine, 1.0)
    if cand.backend.max_concurrency > 0:
        parallel = min(parallel, float(cand.backend.max_concurrency))
    return max(1.0, parallel)


def _ahead(cand: ScoreCandidate) -> int:
    """Requests ahead of a new one (engine queue when known, else the
    router's own in-flight count)."""
    state = _best_state(cand)
    engine_queue = (state.queue_depth if state is not None else None) or 0
    # The engine's count is a snapshot. Our own requests that finished since
    # are still in it, and would make an idle machine look busy.
    return max(engine_queue - cand.own_finished, cand.backend.in_flight)


def decision_inputs(cand: ScoreCandidate) -> dict[str, Any]:
    """What the scorer knew about this candidate, for the decision history."""
    state = _best_state(cand)
    out: dict[str, Any] = {"ahead": _ahead(cand), "rtt_ms": round(cand.rtt_ms, 1)}
    if cand.prefill_wait_s:
        out["prefill_wait_s"] = round(cand.prefill_wait_s, 1)
    if state is not None:
        for name in (
            "loaded",
            "load_s",
            "context_len",
            "queue_running",
            "queue_waiting",
            "prefill_tps",
            "decode_tps",
            "parallel_eff",
            "prompt_overhead_uncached",
            "samples",
        ):
            value = getattr(state, name)
            if value is not None:
                out[name] = round(value, 1) if isinstance(value, float) else value
    return out


def candidate_load(cand: ScoreCandidate) -> float:
    """Work ahead of a new request, in effective parallel slots."""
    return _ahead(cand) / effective_parallel(cand)


def shared_service_s(
    ahead: int, own_s: float, other_s: float, parallel: float
) -> float:
    """Time to finish a request of ``own_s`` single-stream seconds behind
    ``ahead`` requests of ``other_s`` each, on ``parallel`` effective slots
    (processor sharing): alone while the work fits the slots, else the
    engine's whole backlog drains at ``parallel``× single-stream speed."""
    return max(own_s, (ahead * other_s + own_s) / max(1.0, parallel))


def sticky_eligible(cand: ScoreCandidate, candidates: Sequence[ScoreCandidate]) -> bool:
    """May this candidate keep a conversation's affinity right now?

    Not when its cache is gone (model unloaded, node offline), and not when
    taking one more request would push it past ``STICKY_LOAD_FACTOR`` × its
    fair share — bounded-load consistent hashing: affinity must never fold
    one machine while others sit idle.
    """
    if cand.backend.health.status == "offline":
        return False
    state = _best_state(cand)
    if state is not None and state.loaded is False:
        return False
    total = sum(candidate_load(c) for c in candidates) + 1.0
    bound = math.ceil(STICKY_LOAD_FACTOR * total / max(1, len(candidates)))
    after = candidate_load(cand) + 1.0 / effective_parallel(cand)
    return after <= max(1, bound)


def score_candidates(
    candidates: Sequence[ScoreCandidate],
    estimate: RequestEstimate,
    *,
    strategy: str = "least_load",
    sticky_id: str | None = None,
) -> list[ScoredCandidate]:
    """ETA for each candidate, in input order (the caller picks the min)."""
    if not candidates:
        return []
    speeds = {
        id(c): resolve_speeds(
            _best_state(c),
            estimate.prompt_tokens + prompt_overhead(_best_state(c))[1],
        )
        for c in candidates
    }
    known_prefill = [s.prefill_tps for s in speeds.values() if s.prefill_tps]
    known_decode = [s.decode_tps for s in speeds.values() if s.decode_tps]
    median_prefill = statistics.median(known_prefill) if known_prefill else None
    median_decode = statistics.median(known_decode) if known_decode else None
    all_states = [s for c in candidates for s in c.states]
    out_tokens = expected_output(all_states, estimate.max_tokens)
    bias = remote_bias_s(strategy)

    scored: list[ScoredCandidate] = []
    for cand in candidates:
        sp = speeds[id(cand)]
        source = sp.source
        prefill_tps = sp.prefill_tps or median_prefill or PREFILL_PRIOR_TPS
        decode_tps = sp.decode_tps or median_decode or DECODE_PRIOR_TPS
        if not sp.prefill_tps or not sp.decode_tps:
            source += "+median" if (median_prefill or median_decode) else "+prior"
        state = _best_state(cand)
        overhead, overhead_uncached = prompt_overhead(state)
        cold = state is not None and state.loaded is False
        # What a request without this conversation's cache prefills: the
        # payload plus the hidden prompt the engine doesn't serve from cache
        # (all of it right after a load, when the cache is empty).
        full_prompt = estimate.prompt_tokens + (overhead if cold else overhead_uncached)
        prompt = full_prompt
        if sticky_id is not None and cand.backend.id == sticky_id:
            # Affinity is a bonus inside the score, not a pin: only this
            # request's own prefill shrinks.
            if estimate.cached_prefix_measured:
                # Engine tokens: the previous turn's whole prompt, hidden
                # prompt included, is what the engine holds.
                prompt = max(
                    0,
                    estimate.prompt_tokens + overhead - estimate.cached_prefix_tokens,
                )
            else:
                prompt = max(0, full_prompt - estimate.cached_prefix_tokens)
        prefill_s = prompt / prefill_tps
        decode_s = out_tokens / decode_tps
        # Requests queued ahead do not share this conversation's cache, so
        # each one is costed at a full prefill — otherwise a big cached
        # discount would make a deep queue look cheap and pile work on the
        # sticky machine.
        full_service_s = full_prompt / prefill_tps + decode_s
        own_s = prefill_s + decode_s
        # Contention, counted once: speeds are single-stream rates and the
        # backlog shares the engine's effective parallel slots. Those slots
        # are learned from decode rates, and prompts are read one at a time,
        # so never less than the prompts already waiting to be read.
        queue_s = max(
            shared_service_s(
                _ahead(cand), own_s, full_service_s, effective_parallel(cand)
            )
            - own_s,
            cand.prefill_wait_s,
        )

        cold_s = 0.0
        if cold:
            cold_s = sp.load_s or COLD_LOAD_PRIOR_S
        rtt_s = 0.0 if cand.backend.local else max(0.0, cand.rtt_ms) / 1000.0
        bias_s = bias if not cand.backend.local else 0.0
        sub_s = SUBSTITUTE_PENALTY_S if cand.substitute else 0.0
        parts = {
            "rtt": rtt_s,
            "queue": queue_s,
            "cold": cold_s,
            "prefill": prefill_s,
            "decode": decode_s,
            "bias": bias_s,
            "substitute": sub_s,
        }
        scored.append(
            ScoredCandidate(
                backend=cand.backend,
                eta_s=sum(parts.values()),
                parts=parts,
                speed_source=source,
            )
        )
    return scored
