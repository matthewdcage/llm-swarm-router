"""Model profiles — a node's own baseline benchmark (state-aware routing 1b).

A :class:`ModelProfile` is keyed by **(engine, model, settings fingerprint)**:
the same weights on oMLX and on Ollama are two profiles, because the serving
source decides speed, context and cache behaviour. When the engine, its
version, or a setting changes, the fingerprint changes; the old profile is
kept as ``stale`` (still a better prior than nothing) until re-benchmarked.

Profiles persist in ``<state dir>/profiles.json`` — machine-generated state,
never ``config.toml`` (config stays user-owned; Save paths never round-trip
benchmark numbers). Unknown keys are preserved on rewrite, the same
forward-compat rule config follows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import statistics
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from netllm_core.platform import default_state_dir

logger = logging.getLogger(__name__)

__all__ = [
    "BENCH_VERSION",
    "BenchRun",
    "ModelProfile",
    "ProfileStore",
    "profile_from_runs",
    "settings_fingerprint",
]

# Method generation: bump when the benchmark procedure changes, so numbers
# measured differently are never compared.
# 2: per-run nonce at the start of the prompt (netllm_discovery.bench), so
#    prefix caching no longer serves runs 2..n and inflates prefill rates.
BENCH_VERSION = 2
PROFILES_FILE = "profiles.json"
PROFILES_WIRE_VERSION = 1
SHORT_PROMPT_TOKENS = 256
LONG_PROMPT_TOKENS = 2048
BENCH_MAX_TOKENS = 128
BENCH_RUNS = 3


@dataclass
class BenchRun:
    """One streamed benchmark request."""

    prompt_tokens: int
    completion_tokens: int
    ttft_s: float
    total_s: float

    @property
    def prefill_tps(self) -> float | None:
        if self.prompt_tokens <= 0 or self.ttft_s <= 0:
            return None
        return self.prompt_tokens / self.ttft_s

    @property
    def decode_tps(self) -> float | None:
        gen = self.total_s - self.ttft_s
        if self.completion_tokens <= 1 or gen <= 0:
            return None
        # The first token arrived at TTFT; the rest were generated after it.
        return (self.completion_tokens - 1) / gen


@dataclass
class ModelProfile:
    engine: str
    model: str
    fingerprint: str
    backend_id: str = ""
    engine_version: str = ""
    settings: dict[str, Any] = field(default_factory=dict)
    prefill_tps_short: float | None = None
    prefill_tps_long: float | None = None
    decode_tps: float | None = None
    ttft_ms: float | None = None
    load_s: float | None = None
    context_len: int | None = None
    measured_epoch_s: float = 0.0
    bench_version: int = BENCH_VERSION
    netllm_version: str = ""
    stale: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.engine, self.model)

    def to_bench_wire(self) -> dict[str, Any]:
        """The compact ``bench`` sub-object carried on a model_state row."""
        out: dict[str, Any] = {
            "fingerprint": self.fingerprint[:16],
            "measured_epoch_s": round(self.measured_epoch_s, 1),
            "bench_version": self.bench_version,
            "stale": self.stale,
        }
        for name in (
            "prefill_tps_short",
            "prefill_tps_long",
            "decode_tps",
            "ttft_ms",
            "load_s",
        ):
            value = getattr(self, name)
            if value is not None:
                out[name] = round(float(value), 1)
        return out


def settings_fingerprint(
    engine: str, engine_version: str, model: str, settings: dict[str, Any]
) -> str:
    """Stable hash of everything that changes a model's performance."""
    blob = json.dumps(
        {
            "engine": engine,
            "engine_version": engine_version,
            "model": model,
            "settings": {k: settings[k] for k in sorted(settings)},
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _median(values: list[float | None]) -> float | None:
    clean = [v for v in values if v is not None and v > 0]
    return statistics.median(clean) if clean else None


def profile_from_runs(
    *,
    engine: str,
    model: str,
    fingerprint: str,
    short: list[BenchRun],
    long: list[BenchRun],
    load_s: float | None = None,
    **extra: Any,
) -> ModelProfile:
    """Median-of-runs profile. Short runs give TTFT and decode; long runs
    give prefill at a size where it dominates (it is not linear)."""
    decode_runs = [*short, *long]
    return ModelProfile(
        engine=engine,
        model=model,
        fingerprint=fingerprint,
        prefill_tps_short=_median([r.prefill_tps for r in short]),
        prefill_tps_long=_median([r.prefill_tps for r in long]),
        decode_tps=_median([r.decode_tps for r in decode_runs]),
        ttft_ms=_median([r.ttft_s * 1000.0 for r in short]),
        load_s=load_s,
        measured_epoch_s=time.time(),
        **extra,
    )


class ProfileStore:
    """``profiles.json``: this machine's benchmark results, loaded lazily."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._loaded = False
        self._profiles: dict[tuple[str, str], ModelProfile] = {}
        # Top-level keys a newer build wrote: re-emitted verbatim on save.
        self._extra: dict[str, Any] = {}
        self.machine: dict[str, Any] = {}

    @property
    def path(self) -> Path:
        return self._path or (default_state_dir() / PROFILES_FILE)

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            logger.warning("ignoring unreadable %s: %s", self.path, exc)
            return
        if not isinstance(raw, dict):
            return
        known = {f for f in ModelProfile.__dataclass_fields__}
        for row in raw.get("models") or []:
            if not isinstance(row, dict):
                continue
            try:
                prof = ModelProfile(**{k: v for k, v in row.items() if k in known})
            except TypeError:
                continue
            if prof.bench_version != BENCH_VERSION:
                prof.stale = True
            self._profiles[prof.key] = prof
        machine = raw.get("machine")
        if isinstance(machine, dict):
            self.machine = machine
        self._extra = {
            k: v for k, v in raw.items() if k not in ("v", "models", "machine")
        }

    def get(self, engine: str, model: str) -> ModelProfile | None:
        self._ensure_loaded()
        return self._profiles.get((engine, model))

    def current(self, engine: str, model: str, fingerprint: str) -> ModelProfile | None:
        """The profile, marked stale when its fingerprint no longer matches."""
        prof = self.get(engine, model)
        if prof is not None and prof.fingerprint != fingerprint and not prof.stale:
            prof.stale = True
        return prof

    def all(self) -> list[ModelProfile]:
        self._ensure_loaded()
        return list(self._profiles.values())

    def put(self, profile: ModelProfile) -> None:
        self._ensure_loaded()
        self._profiles[profile.key] = profile
        self.save()

    def save(self) -> None:
        self._ensure_loaded()
        doc = {
            **self._extra,
            "v": PROFILES_WIRE_VERSION,
            "machine": self.machine,
            "models": [asdict(p) for p in self._profiles.values()],
        }
        path = self.path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".profiles-")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("could not write %s: %s", path, exc)
