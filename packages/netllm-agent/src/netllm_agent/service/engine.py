"""The failover loop — one implementation, every non-streaming surface
(F-24/F-26 plan §3 Phase 6).

``run_with_failover`` is the collapse of ``proxy_chat_completion``'s,
``proxy_embeddings``' and ``proxy_messages``' three hand-copied loops. Each
one used to re-derive the same six steps (select, acquire, invoke, restore,
account, release) with small accidental differences, which is the mechanism
behind every divergence in behavior-matrix.md: a fix landed on one copy.

The loop takes a :class:`~netllm_agent.request_plan.RequestPlan` (what was
decided before routing) and a
:class:`~netllm_agent.service.surfaces.base.SurfaceAdapter` (everything that varies
per surface) and walks the adapter's
:class:`~netllm_agent.candidates.CandidateSchedule` in two phases:

1. the **strategy phase** — up to ``schedule.strategy_attempts`` rounds of
   ``_select_backend_for_request``, each excluding the rows that have
   already failed this request plus the rows that are dialect-ineligible;
2. the **fallback phase** — ``schedule.fallback_tiers`` in order, no
   strategy and no health filter, bounded by ``schedule.max_attempts``
   (D7). Empty on the OpenAI surfaces, so the phase is a no-op there.

Then :meth:`SurfaceAdapter.exhaustion_error` ends the request.

**Anti-erosion invariant** (plan §1, enforced by
``tests/contract/test_engine_erosion.py`` and ``scripts/check-engine-erosion.py``):
this module must never reference a ``Surface`` member, import a
``surfaces/`` module other than ``base``, or branch on ``plan.surface`` /
the adapter's concrete type. A new per-surface need extends the adapter
protocol. This is the property that makes "exactly one failover loop" hold
over time rather than just today.

Streaming (plan §3 Phase 7)
---------------------------

``open_stream`` walks the *same* two-phase schedule, but its per-attempt
unit is **select → acquire → connect → first event**: it returns a
:class:`StreamSession` only once an upstream stream has actually produced
its first event. That makes the post-F-32 pre-flight shape structural
rather than a convention held up by ``routes.inference.started_stream`` — everything
that can still choose a different backend happens before the caller has a
session, and everything after the session exists is unretryable by
construction.

:class:`StreamSession` then owns the rest of the request: per-line model
restore, usage capture, success accounting, shard completion, the
``yielded_any`` no-replay rule, and release — on clean end, on mid-stream
failure, and on the client disconnecting (``GeneratorExit``) alike.
"""

from __future__ import annotations

import contextvars
import logging
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from netllm_core.mesh_capacity import local_agent_saturated
from netllm_core.pool import Backend

from netllm_agent.candidates import CandidateSchedule
from netllm_agent.metrics import BACKEND_IN_FLIGHT
from netllm_agent.request_plan import RequestPlan

from .core import AgentCapacityExceeded
from .peer_routing import backend_for_v1_attempt, next_peer_v1_base_url

if TYPE_CHECKING:  # pragma: no cover - typing only
    # Annotation-only (PEP 563). Importing the adapter protocol at
    # runtime would make `engine` and `surfaces` a genuine import
    # cycle now that the surface entry points live in `surfaces/*`
    # and call back into the engine. The anti-erosion gate still
    # reads this node: `surfaces.base` is the one allowed import.
    from .accounting import AttemptRecorder
    from .surfaces.base import Invocation, SurfaceAdapter

# The backend the attempt walk handed out last for this request. Both entry
# points (non-streaming loop, open_stream) run in the route handler's own
# context, so the route reads it after the call returns or after the first
# streamed chunk and sends x-netllm-served-by / x-netllm-node (live finding:
# clients could not tell which machine served them).
SERVED_BY: contextvars.ContextVar[Backend | None] = contextvars.ContextVar(
    "netllm_served_by", default=None
)

logger = logging.getLogger(__name__)

__all__ = ["StreamSession", "open_stream", "run_with_failover"]


def _assert_mesh_self_admission(
    adapter: SurfaceAdapter,
    plan: RequestPlan,
    backend: Backend,
) -> None:
    """Reject terminating local hops when this agent is at ``max_concurrency``."""
    if not plan.routing.local_only or not backend.local:
        return
    pool = adapter.service.pool
    if not pool.mesh_self_admission_enabled:
        return
    if local_agent_saturated(pool.backends, pool.agent_max_concurrency):
        raise AgentCapacityExceeded(pool.agent_max_concurrency)


async def run_with_failover(adapter: SurfaceAdapter, plan: RequestPlan) -> Any:
    """Route one non-streaming request, retrying across candidates.

    Admission was taken by ``build_request_plan`` (before the caller's
    first ``await``); the matching release is this function's ``finally``,
    so it happens on success, on exhaustion, on an unclassified exception
    and on cancellation alike.
    """
    service = adapter.service
    try:
        await service.refresh_local_backends()
        schedule = adapter.candidates(plan)
        recorder = service.new_attempt_recorder(plan)
        last_error: Exception | None = None
        tried: set[str] = set()

        async for attempt, backend in _walk_schedule(adapter, plan, schedule, tried):
            try:
                return await _run_attempt(adapter, plan, backend, recorder, attempt)
            except Exception as exc:
                if not adapter.classify_error(exc):
                    raise
                last_error = exc
                # Purely "this backend failed this request" (D8): dialect
                # eligibility is the schedule's ``ineligible_ids``.
                tried.add(backend.id)

        raise adapter.exhaustion_error(plan, last_error)
    finally:
        service._source_release(plan.source.id)


async def _walk_schedule(
    adapter: SurfaceAdapter,
    plan: RequestPlan,
    schedule: CandidateSchedule,
    tried: set[str],
) -> AsyncIterator[tuple[int, Backend]]:
    """The two-phase candidate walk, shared by both entry points.

    Phase one runs ``_select_backend_for_request`` up to
    ``schedule.strategy_attempts`` times, re-reading ``tried`` on every
    round — the caller adds to it between yields, which is how a failed
    backend stops being selectable without the walk knowing why it failed.
    Phase two replays ``schedule.fallback_tiers`` in order, no strategy and
    no health filter, bounded by the *same* attempt budget the strategy
    phase spends from (D7); it used to be an unbounded ``for`` that ran past
    ``max_attempts`` by construction, because the cap only ever measured the
    pool.

    Both the non-streaming loop and ``open_stream`` walk it. If they did not,
    "failover order" would be two things again — which is the F-24 defect in
    miniature.
    """
    service = adapter.service
    routing = plan.routing
    attempt = 0
    while attempt < schedule.strategy_attempts:
        attempt += 1
        backend = await service._offload_if_probing(
            service._select_backend_for_request,
            plan.model,
            routing.strategy,
            attempt,
            plan.shard,
            local_only=routing.local_only,
            exact_model_only=plan.exact_model_only,
            prefer_provider=routing.prefer_provider,
            prefer_cloud=schedule.prefer_cloud,
            exclude_ids=schedule.exclusions(tried),
            pinned=routing.pinned_backend,
            cloud_provider_allowlist=routing.cloud_provider_allowlist,
            extra_candidates=list(schedule.extra_candidates),
            required_capability=plan.required_capability,
            scoring=routing.scoring,
            estimate=plan.estimate,
        )
        if backend is None:
            break
        SERVED_BY.set(backend)
        yield attempt, backend

    for backend in schedule.fallback_backends():
        if attempt >= schedule.max_attempts:
            break
        attempt += 1
        SERVED_BY.set(backend)
        yield attempt, backend


async def _run_attempt(
    adapter: SurfaceAdapter,
    plan: RequestPlan,
    backend: Backend,
    recorder: AttemptRecorder,
    attempt: int,
) -> Any:
    """One acquire → invoke → account → release cycle.

    Everything between ``acquire`` and the ``finally`` is inside the timed
    region, including upstream-client construction and per-backend model
    resolution: those can fail too, and counting their failures nowhere is
    exactly the D2 hole this phase must not reopen.
    """
    service = adapter.service
    _assert_mesh_self_admission(adapter, plan, backend)
    v1_base = backend.base_url
    retry_peer_path = True
    while retry_peer_path:
        retry_peer_path = False
        use_backend = backend_for_v1_attempt(backend, v1_base)
        service.pool.acquire(backend)
        BACKEND_IN_FLIGHT.labels(backend=use_backend.base_url).set(backend.in_flight)
        t0 = time.monotonic()
        try:
            await service.ensure_backend_ready(use_backend)
            invocation = adapter.build_invocation(plan, use_backend)
            result = await adapter.invoke(plan, invocation)
            result = adapter.restore_model(plan, invocation, result)
            latency_s = time.monotonic() - t0
            prompt_tokens, completion_tokens = adapter.extract_usage(result)
            recorder.observe_result(result)
            recorder.success(
                backend=use_backend,
                model=plan.model,
                latency_s=latency_s,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                shard=plan.shard,
            )
            return result
        except Exception as exc:
            if adapter.classify_error(exc):
                recorder.failure(backend=use_backend, model=plan.model, exc=exc)
                nxt = next_peer_v1_base_url(backend, v1_base, exc)
                if nxt:
                    logger.warning(
                        "%s %s failed (attempt %s), retry peer path %s: %s",
                        adapter.log_label,
                        v1_base,
                        attempt,
                        nxt,
                        exc,
                    )
                    v1_base = nxt
                    retry_peer_path = True
                else:
                    logger.warning(
                        "%s %s failed (attempt %s): %s",
                        adapter.log_label,
                        use_backend.base_url,
                        attempt,
                        exc,
                    )
            if not retry_peer_path:
                raise
        finally:
            service.pool.release(backend, plan.estimate)
            BACKEND_IN_FLIGHT.labels(backend=use_backend.base_url).set(
                backend.in_flight
            )
            service._update_health_metrics()


async def open_stream(adapter: SurfaceAdapter, plan: RequestPlan) -> StreamSession:
    """Route one streaming request up to (and including) its first event.

    The shape is the point. Selection, acquisition, the upstream call *and*
    the first event all happen here, inside the failover walk, so:

    - every recoverable failure — no candidate, a refused connection, a
      500 on the request, a drop before frame 0 — happens while this
      coroutine is still being awaited, which is where the route layer can
      still turn it into a real HTTP status (F-32). It cannot become a
      200-with-an-aborted-body, and that is now true by construction rather
      than because ``routes.inference.started_stream`` remembers to pull a chunk;
    - conversely, once a :class:`StreamSession` exists, a byte is already
      spoken for. Retrying past that point would replay a second upstream
      response into one SSE body, so the session never retries — the
      ``yielded_any`` rule, expressed as a type rather than as a flag.

    Admission (taken in ``build_request_plan``) is released here on every
    path that does *not* return a session; the session owns it otherwise.
    """
    service = adapter.service
    try:
        await service.refresh_local_backends()
        schedule = adapter.candidates(plan)
        recorder = service.new_attempt_recorder(plan)
        last_error: Exception | None = None
        tried: set[str] = set()

        async for attempt, backend in _walk_schedule(adapter, plan, schedule, tried):
            try:
                return await _connect_stream(adapter, plan, backend, recorder, attempt)
            except Exception as exc:
                if not adapter.classify_error(exc):
                    raise
                last_error = exc
                tried.add(backend.id)

        raise adapter.exhaustion_error(plan, last_error)
    except BaseException:
        # Not `finally`: on the success path the session inherits the
        # admission slot and releases it when the stream ends.
        service._source_release(plan.source.id)
        raise


async def _connect_stream(
    adapter: SurfaceAdapter,
    plan: RequestPlan,
    backend: Backend,
    recorder: AttemptRecorder,
    attempt: int,
) -> StreamSession:
    """Acquire one backend and pull the stream's first event.

    Mirrors ``_run_attempt``: the upstream client construction and the
    per-backend model resolution are inside the timed, accounted region,
    because a failure there is still this backend's failure (D2).

    On failure the backend is released here — there is no session to own
    it yet. On success the release moves to the session.
    """
    service = adapter.service
    _assert_mesh_self_admission(adapter, plan, backend)
    v1_base = backend.base_url
    retry_peer_path = True
    use_backend = backend
    invocation = None
    stream = None
    first: str | None = None
    t0 = time.monotonic()
    while retry_peer_path:
        retry_peer_path = False
        use_backend = backend_for_v1_attempt(backend, v1_base)
        service.pool.acquire(backend)
        BACKEND_IN_FLIGHT.labels(backend=use_backend.base_url).set(backend.in_flight)
        t0 = time.monotonic()
        try:
            await service.ensure_backend_ready(use_backend)
            invocation = adapter.build_invocation(plan, use_backend)
            stream = adapter.invoke_stream(plan, invocation).__aiter__()
            try:
                first = await anext(stream)
            except StopAsyncIteration:
                first = None
        except BaseException as exc:
            if isinstance(exc, Exception) and adapter.classify_error(exc):
                recorder.failure(backend=use_backend, model=plan.model, exc=exc)
                nxt = next_peer_v1_base_url(backend, v1_base, exc)
                if nxt:
                    logger.warning(
                        "%s stream %s failed (attempt %s), retry peer path %s: %s",
                        adapter.log_label,
                        v1_base,
                        attempt,
                        nxt,
                        exc,
                    )
                    v1_base = nxt
                    retry_peer_path = True
                else:
                    logger.warning(
                        "%s stream %s failed (attempt %s): %s",
                        adapter.log_label,
                        use_backend.base_url,
                        attempt,
                        exc,
                    )
            if retry_peer_path:
                _release_backend(service, backend, plan)
                continue
            _release_backend(service, backend, plan)
            raise
    return StreamSession(
        adapter=adapter,
        plan=plan,
        invocation=invocation,
        backend=use_backend,
        recorder=recorder,
        stream=stream,
        first=first,
        started_at=t0,
        attempt=attempt,
    )


def _release_backend(service: Any, backend: Backend, plan: RequestPlan) -> None:
    service.pool.release(backend, plan.estimate)
    BACKEND_IN_FLIGHT.labels(backend=backend.base_url).set(backend.in_flight)
    service._update_health_metrics()


class StreamSession:
    """A live upstream stream, plus everything that must happen around it.

    Constructed only by :func:`open_stream`, only after the upstream has
    produced its first event. Iterating it yields the client-facing SSE
    chunks; it is single-use.

    Three properties are worth stating outright, because each one was a
    hand-copied fragment in two loops before this type existed:

    **No replay.** A classified failure mid-stream ends the request with
    ``adapter.mid_stream_error_frame`` and never selects another backend.

    **Chunks are never held back.** Each upstream chunk is handed on the
    moment it arrives — see :meth:`_pump`. The engine used to read one
    chunk ahead, which delayed every token by one inter-token interval
    (100 ms at 10 tok/s) for nothing the client could see.

    **Accounting is not owed to the consumer.** Success is recorded just
    before the surface's terminator chunk is handed on
    (``adapter.is_stream_terminator``), or when the upstream ends if it
    never sent one. A consumer that stops reading at its own terminator
    (the Responses bridge ``break``s at ``data: [DONE]``) therefore cannot
    strand the accounting, which is exactly what D16 was.

    **Release is unconditional.** Clean end, mid-stream failure, client
    disconnect (``GeneratorExit`` raised at the suspended ``yield``) and
    cancellation all run :meth:`release`, which returns the pool slot, the
    in-flight gauge and the per-source admission slot exactly once.
    """

    __slots__ = (
        "_adapter",
        "_attempt",
        "_backend",
        "_completion_tokens",
        "_first",
        "_invocation",
        "_plan",
        "_prompt_tokens",
        "_recorder",
        "_released",
        "_started_at",
        "_stream",
    )

    def __init__(
        self,
        *,
        adapter: SurfaceAdapter,
        plan: RequestPlan,
        invocation: Invocation,
        backend: Backend,
        recorder: AttemptRecorder,
        stream: AsyncIterator[str],
        first: str | None,
        started_at: float,
        attempt: int,
    ) -> None:
        self._adapter = adapter
        self._plan = plan
        self._invocation = invocation
        self._backend = backend
        self._recorder = recorder
        self._stream = stream
        self._first = first
        self._started_at = started_at
        self._attempt = attempt
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._released = False

    @property
    def backend(self) -> Backend:
        """The backend serving this stream (the last candidate tried)."""
        return self._backend

    def __aiter__(self) -> AsyncIterator[str]:
        return self._pump()

    async def _pump(self) -> AsyncIterator[str]:
        """Hand each chunk on as it arrives; settle at the terminator.

        Each turn folds the chunk's usage in, settles the attempt's success
        if the chunk is the surface's terminator, hands the chunk on, and
        only then pulls the next one. Settling *before* the terminator
        leaves is what D16 needs: the consumer may stop reading the moment
        it sees that frame, and accounting behind it would never run.

        An upstream that ends without a terminator is settled when it ends,
        after its last chunk — no consumer can stop early without a
        terminator to stop at, so that path is always reached. A classified
        failure *after* the terminator changes nothing the client sees and
        must not book a failure on top of the success already recorded.
        """
        adapter, plan = self._adapter, self._plan
        settled = False
        try:
            chunk = self._first
            while chunk is not None:
                # UI-2: time-to-first-token is stamped by the recorder at the
                # first content-bearing frame, one call site for every
                # streaming surface. A no-op once the stamp is taken.
                self._recorder.observe_stream_chunk(chunk, started_at=self._started_at)
                p, c = adapter.extract_stream_usage(chunk)
                self._prompt_tokens = max(self._prompt_tokens, p)
                self._completion_tokens = max(self._completion_tokens, c)

                if not settled and adapter.is_stream_terminator(chunk):
                    self._record_success()
                    settled = True

                yield adapter.restore_stream_line(plan, self._invocation, chunk)

                try:
                    chunk = await anext(self._stream)
                except StopAsyncIteration:
                    chunk = None
                except Exception as exc:
                    if not adapter.classify_error(exc):
                        raise
                    if settled:
                        logger.debug(
                            "%s stream %s failed after its terminator: %s",
                            adapter.log_label,
                            self._backend.base_url,
                            exc,
                        )
                        return
                    self._record_failure(exc)
                    # Bytes are already on the wire; the only honest ending
                    # is this surface's error frame plus its terminator.
                    for frame in adapter.mid_stream_error_frame(exc):
                        yield frame
                    return
            if not settled:
                self._record_success()
        finally:
            self.release()

    def _record_success(self) -> None:
        self._recorder.success(
            backend=self._backend,
            model=self._plan.model,
            latency_s=time.monotonic() - self._started_at,
            prompt_tokens=self._prompt_tokens,
            completion_tokens=self._completion_tokens,
            shard=self._plan.shard,
        )

    def _record_failure(self, exc: Exception) -> None:
        self._recorder.failure(backend=self._backend, model=self._plan.model, exc=exc)
        logger.warning(
            "%s stream %s failed mid-stream (attempt %s): %s",
            self._adapter.log_label,
            self._backend.base_url,
            self._attempt,
            exc,
        )

    def release(self) -> None:
        """Return the pool slot and the admission slot. Idempotent."""
        if self._released:
            return
        self._released = True
        service = self._adapter.service
        _release_backend(service, self._backend, self._plan)
        service._source_release(self._plan.source.id)
