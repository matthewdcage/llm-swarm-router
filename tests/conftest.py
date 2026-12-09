"""Shared pytest fixtures across integration tests."""

import pytest

pytest_plugins = ["test_e2e_two_agents"]


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path_factory, monkeypatch):
    """Benchmark profiles live in the platform state dir; never read or
    write the developer's real one from a test."""
    monkeypatch.setenv("NETLLM_STATE_DIR", str(tmp_path_factory.mktemp("state")))
