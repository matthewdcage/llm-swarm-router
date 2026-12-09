"""State-aware routing item 1b — machine + model profiles and the benchmark.

A node benchmarks its own engines, stores the result in the state dir and
advertises it. The rules that matter most: a profile is keyed by the
serving engine; settings changes invalidate it; automatic runs never load a
model, never run while busy or on battery; benchmark traffic stays out of
the passive EWMAs.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from netllm_core.machine_profile import (
    gather_machine_profile,
    normalize_machine_profile,
    on_ac_power,
)
from netllm_core.model_profile import (
    BenchRun,
    ModelProfile,
    ProfileStore,
    profile_from_runs,
    settings_fingerprint,
)
from netllm_core.model_state import ModelState
from netllm_core.models import Backend, NetllmConfig
from netllm_discovery.bench import BenchError, filler_prompt, run_stream_bench

# ---------------------------------------------------------------- machine


def _runner(table: dict[str, str]):
    def run(cmd: list[str]) -> str | None:
        return table.get(" ".join(cmd))

    return run


def test_macos_profile_from_sysctl() -> None:
    prof = gather_machine_profile(
        system="Darwin",
        machine="arm64",
        run=_runner(
            {
                "sysctl -n machdep.cpu.brand_string": "Apple M4 Pro\n",
                "sysctl -n hw.memsize": str(64 * 1024**3),
                "sysctl -n hw.ncpu": "14",
                "pmset -g batt": "Now drawing from 'Battery Power'\n",
            }
        ),
        read=lambda p: None,
    )
    assert prof.cpu_model == "Apple M4 Pro"
    assert prof.ram_gb == pytest.approx(64.0)
    assert prof.cpu_cores == 14
    assert prof.unified_memory is True
    assert prof.gpus[0]["name"] == "Apple M4 Pro"
    assert prof.on_ac_power is False


def test_linux_profile_with_and_without_nvidia() -> None:
    files = {
        "/proc/cpuinfo": "model name\t: AMD Ryzen 9 7950X\n",
        "/proc/meminfo": "MemTotal:       65536000 kB\n",
    }
    smi = "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits"
    prof = gather_machine_profile(
        system="Linux",
        machine="x86_64",
        run=_runner({smi: "NVIDIA GeForce RTX 4090, 24564\n"}),
        read=files.get,
    )
    assert prof.cpu_model == "AMD Ryzen 9 7950X"
    assert prof.ram_gb == pytest.approx(62.5, rel=0.01)
    assert prof.gpus == [{"name": "NVIDIA GeForce RTX 4090", "vram_gb": 24.0}]
    assert prof.unified_memory is False

    bare = gather_machine_profile(
        system="Linux", machine="x86_64", run=_runner({}), read=lambda p: None
    )
    assert bare.gpus == [] and bare.ram_gb == 0.0


def test_ac_power_unknown_is_none() -> None:
    assert on_ac_power("Darwin", run=_runner({})) is None
    assert on_ac_power("Plan9") is None


def test_normalize_machine_profile_is_defensive() -> None:
    assert normalize_machine_profile("x") is None
    out = normalize_machine_profile(
        {
            "os": "Darwin",
            "ram_gb": "lots",
            "cpu_cores": True,
            "on_ac_power": "yes",
            "gpus": [{"name": "M4", "vram_gb": 64}, "junk", {"vram_gb": 1}],
        }
    )
    assert out == {"os": "Darwin", "gpus": [{"name": "M4", "vram_gb": 64.0}]}


# ------------------------------------------------------------ fingerprint


def test_fingerprint_changes_only_on_meaningful_change() -> None:
    base = settings_fingerprint("omlx", "", "q", {"context_len": 32768})
    assert base == settings_fingerprint("omlx", "", "q", {"context_len": 32768})
    assert base != settings_fingerprint("ollama", "", "q", {"context_len": 32768})
    assert base != settings_fingerprint("omlx", "0.3", "q", {"context_len": 32768})
    assert base != settings_fingerprint("omlx", "", "q", {"context_len": 8192})
    assert base != settings_fingerprint("omlx", "", "q2", {"context_len": 32768})


def test_store_marks_mismatched_fingerprint_stale(tmp_path: Path) -> None:
    store = ProfileStore(tmp_path / "profiles.json")
    store.put(ModelProfile(engine="omlx", model="q", fingerprint="a"))
    assert store.current("omlx", "q", "a").stale is False
    assert store.current("omlx", "q", "b").stale is True
    assert store.get("ollama", "q") is None, "keyed by serving engine"


def test_store_round_trip_preserves_unknown_keys(tmp_path: Path) -> None:
    path = tmp_path / "profiles.json"
    path.write_text(
        json.dumps(
            {
                "v": 7,
                "future_section": {"keep": True},
                "models": [
                    {
                        "engine": "omlx",
                        "model": "q",
                        "fingerprint": "f",
                        "decode_tps": 40.0,
                        "new_field": 1,
                    },
                    {
                        "engine": "old",
                        "model": "m",
                        "fingerprint": "g",
                        "bench_version": 0,
                    },
                    "junk",
                ],
            }
        )
    )
    store = ProfileStore(path)
    assert store.get("omlx", "q").decode_tps == 40.0
    assert store.get("old", "m").stale is True, "older method is never current"
    store.put(ModelProfile(engine="vllm", model="z", fingerprint="h"))
    doc = json.loads(path.read_text())
    assert doc["future_section"] == {"keep": True}
    assert {m["engine"] for m in doc["models"]} == {"omlx", "old", "vllm"}


def test_store_tolerates_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "profiles.json"
    path.write_text("{not json")
    assert ProfileStore(path).all() == []


def test_profile_maths_median_and_decode_excludes_first_token() -> None:
    short = [
        BenchRun(256, 129, ttft_s=0.25, total_s=3.45),
        BenchRun(256, 129, ttft_s=0.20, total_s=3.40),
        BenchRun(256, 129, ttft_s=0.30, total_s=3.50),
    ]
    long = [BenchRun(2048, 129, ttft_s=2.0, total_s=5.2)] * 3
    prof = profile_from_runs(
        engine="omlx", model="q", fingerprint="f", short=short, long=long
    )
    assert prof.ttft_ms == pytest.approx(250.0)
    assert prof.prefill_tps_short == pytest.approx(1024.0)
    assert prof.prefill_tps_long == pytest.approx(1024.0)
    assert prof.decode_tps == pytest.approx(40.0)
    wire = prof.to_bench_wire()
    assert wire["decode_tps"] == 40.0 and wire["fingerprint"] == "f"


# ------------------------------------------------------------------ bench


def _sse(*chunks: dict, usage: dict | None = None) -> bytes:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    if usage:
        lines.append(f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n")
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def _delta(text: str, key: str = "content") -> dict:
    return {"choices": [{"delta": {key: text}}]}


@pytest.mark.asyncio
async def test_stream_bench_uses_engine_usage() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        body = _sse(
            _delta("", "role"),
            _delta("think", "reasoning_content"),
            _delta("Once"),
            _delta(" upon"),
            usage={"prompt_tokens": 300, "completion_tokens": 3},
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        run = await run_stream_bench(
            "http://127.0.0.1:8080/v1", "q", c, prompt_tokens=256, max_tokens=128
        )
    assert seen["stream"] is True and seen["temperature"] == 0
    assert seen["max_tokens"] == 128
    assert run.prompt_tokens == 300 and run.completion_tokens == 3
    assert run.ttft_s <= run.total_s


@pytest.mark.asyncio
async def test_stream_bench_counts_chunks_without_usage_and_errors() -> None:
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(_delta("a"), _delta("b")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok)) as c:
        run = await run_stream_bench(
            "http://h/v1", "q", c, prompt_tokens=64, max_tokens=8
        )
    assert run.completion_tokens == 2 and run.prompt_tokens == 64

    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="model not found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad)) as c:
        with pytest.raises(BenchError, match="404"):
            await run_stream_bench("http://h/v1", "q", c, prompt_tokens=8, max_tokens=8)

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse())

    async with httpx.AsyncClient(transport=httpx.MockTransport(empty)) as c:
        with pytest.raises(BenchError, match="no content"):
            await run_stream_bench("http://h/v1", "q", c, prompt_tokens=8, max_tokens=8)


def test_filler_prompt_is_deterministic_and_sized() -> None:
    assert filler_prompt(256) == filler_prompt(256)
    assert len(filler_prompt(256).split()) == 256


# --------------------------------------------------------------- service

OMLX = Backend(id="omlx", base_url="http://127.0.0.1:8080/v1", provider="omlx")


def _service():
    from netllm_agent.service import AgentService

    svc = AgentService(NetllmConfig())
    svc.pool.set_backends([OMLX.model_copy(deep=True)])
    svc._machine_profile = gather_machine_profile(
        system="Linux", machine="x86_64", run=_runner({}), read=lambda p: None
    )
    svc._machine_profile.on_ac_power = True
    svc._machine_ac_checked = time.monotonic()
    return svc


def _fake_bench(calls: list):
    async def fake(
        base_url, model, client, *, prompt_tokens, max_tokens, api_key="", timeout_s=0
    ):
        calls.append((model, prompt_tokens))
        ttft = 0.25 if prompt_tokens < 1000 else 2.0
        if len(calls) == 1:
            ttft += 20.0  # warm-up includes the cold load
        return BenchRun(prompt_tokens, 129, ttft_s=ttft, total_s=ttft + 3.2)

    return fake


@pytest.mark.asyncio
async def test_bench_model_stores_advertises_and_skips_ewmas() -> None:
    svc = _service()
    svc.pool.model_state.apply_probe(
        "omlx",
        [ModelState(backend_id="", model="q", engine="omlx", loaded=True)],
        authoritative=False,
    )
    calls: list = []
    with patch("netllm_agent.service.profiles.run_stream_bench", _fake_bench(calls)):
        prof = await svc.bench_model(svc.pool.backends[0], "q")
    assert len(calls) == 7, "1 warm-up + 3 short + 3 long"
    assert prof.engine == "omlx" and prof.decode_tps == pytest.approx(40.0)
    assert prof.load_s is None, "warm model: no cold-load measurement"
    assert svc.profiles.path.is_file()
    state = svc.pool.model_state.get("omlx", "q")
    assert state.samples == 0 and state.decode_tps is None, "bench ≠ passive"
    rows = svc.status_payload()["model_state"]["rows"]
    assert rows[0]["bench"]["decode_tps"] == 40.0
    assert svc.status_payload()["machine_profile"]["os"] == "Linux"


@pytest.mark.asyncio
async def test_bench_refuses_unloaded_unless_allowed() -> None:
    from netllm_agent.service.profiles import BenchRefused

    svc = _service()
    svc.pool.model_state.apply_probe(
        "omlx",
        [ModelState(backend_id="", model="q", engine="omlx", loaded=False)],
        authoritative=False,
    )
    calls: list = []
    with patch("netllm_agent.service.profiles.run_stream_bench", _fake_bench(calls)):
        with pytest.raises(BenchRefused, match="not loaded"):
            await svc.bench_model(svc.pool.backends[0], "q")
        assert calls == []
        prof = await svc.bench_model(svc.pool.backends[0], "q", allow_load=True)
    assert prof.load_s == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_bench_refuses_peer_and_anthropic_rows() -> None:
    from netllm_agent.service.profiles import BenchRefused

    svc = _service()
    peer = Backend(id="peer:x", base_url="http://10.0.0.2:11400/v1", local=False)
    anth = Backend(id="a", base_url="http://127.0.0.1:9/v1", api_format="anthropic")
    svc.pool.set_backends([peer, anth])
    with pytest.raises(BenchRefused):
        await svc.bench_model(peer, "q")
    with pytest.raises(BenchRefused):
        await svc.bench_model(anth, "q")


def _loaded(svc, model="q", **kw):
    svc.pool.model_state.apply_probe(
        "omlx",
        [ModelState(backend_id="", model=model, engine="omlx", loaded=True, **kw)],
        authoritative=False,
    )


def test_auto_bench_candidate_rules(monkeypatch) -> None:
    svc = _service()
    _loaded(svc)
    svc.pool.last_activity = 0.0
    assert svc._auto_bench_candidate() is not None

    svc.pool.last_activity = time.monotonic()
    assert svc._auto_bench_candidate() is None, "recent traffic"
    svc.pool.last_activity = 0.0

    svc._machine_profile.on_ac_power = False
    assert svc._auto_bench_candidate() is None, "on battery"
    svc._machine_profile.on_ac_power = True

    svc.pool.backends[0].in_flight = 1
    assert svc._auto_bench_candidate() is None, "busy backend"
    svc.pool.backends[0].in_flight = 0

    monkeypatch.setenv("NETLLM_AUTO_BENCH", "0")
    assert svc._auto_bench_candidate() is None, "opt-out"
    monkeypatch.delenv("NETLLM_AUTO_BENCH")

    _loaded(svc, queue_running=2)
    assert svc._auto_bench_candidate() is None, "engine queue busy"


def test_auto_bench_never_picks_unloaded_or_current() -> None:
    svc = _service()
    svc.pool.model_state.apply_probe(
        "omlx",
        [ModelState(backend_id="", model="cold", engine="omlx", loaded=False)],
        authoritative=False,
    )
    assert svc._auto_bench_candidate() is None
    _loaded(svc, model="warm")
    backend = svc.pool.backends[0]
    svc.profiles.put(
        ModelProfile(
            engine="omlx",
            model="warm",
            fingerprint=svc.fingerprint_for(backend, "warm"),
        )
    )
    assert svc._auto_bench_candidate() is None, "already current"
    # A settings change (new loaded context) makes it stale → re-bench.
    _loaded(svc, model="warm", context_len=8192)
    assert svc._auto_bench_candidate() == (backend, "warm")


@pytest.mark.asyncio
async def test_auto_bench_marks_overlapped_run_stale() -> None:
    svc = _service()
    _loaded(svc)

    async def overlapping(*a, **kw):
        svc.pool.last_activity = time.monotonic()
        return BenchRun(256, 129, ttft_s=0.2, total_s=3.4)

    with patch("netllm_agent.service.profiles.run_stream_bench", overlapping):
        prof = await svc.auto_bench_once()
    assert prof is not None and prof.stale is True


@pytest.mark.asyncio
async def test_heartbeat_machine_profile_ingest() -> None:
    from netllm_agent.service import AgentService

    svc = AgentService(NetllmConfig())
    await svc.handle_heartbeat(
        {
            "agent_id": "p1",
            "listen_url": "http://10.0.0.5:11400",
            "hostname": "mini",
            "machine_profile": {"os": "Darwin", "ram_gb": 64, "unified_memory": True},
        }
    )
    assert svc.swarm.peers["p1"].machine_profile["ram_gb"] == 64.0
    await svc.handle_heartbeat(
        {"agent_id": "p2", "listen_url": "http://10.0.0.6:11400"}
    )
    assert svc.swarm.peers["p2"].machine_profile is None
    assert svc.model_state_payload()["machines"]["mini"]["os"] == "Darwin"


def test_cli_bench_table_renders() -> None:
    from netllm_cli.ui import bench_results_table, console

    with console.capture() as cap:
        bench_results_table(
            [
                {
                    "backend_id": "omlx",
                    "engine": "omlx",
                    "model": "Qwen3-4bit",
                    "profile": {
                        "prefill_tps_long": 812.0,
                        "decode_tps": 41.0,
                        "ttft_ms": 380.0,
                    },
                },
                {"backend_id": "ollama", "model": "x", "error": "not loaded"},
            ]
        )
    out = cap.get()
    assert "omlx" in out and "812" in out and "not loaded" in out
