"""`netllm keep-awake` — keep this computer awake while it serves models.

Sets `agent.keep_awake` and shows what the OS actually granted. A running
agent is changed through `POST /netllm/v1/admin/config` (persisted and
hot-applied, no restart); with no agent answering, the config file is edited
and the setting applies at the next start.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import typer
from netllm_core.config import load_config, save_config
from netllm_core.keep_awake import keep_awake_summary, os_limits
from netllm_core.models import NetllmConfig

from netllm_cli.commands._common import _config_path_option, _normalize_agent_url
from netllm_cli.ui import console, listen_url, print_error

#: Accepted spellings → config value. `on` is the everyday word for the
#: default "keep serving" behaviour.
_STATE_ALIASES = {
    "on": "while_serving",
    "while_serving": "while_serving",
    "while-serving": "while_serving",
    "always": "always",
    "off": "off",
}

_MODE_HELP = {
    "off": "Never hold the machine awake (default).",
    "while_serving": "Hold it awake while a local model engine is online.",
    "always": "Hold it awake for as long as the agent runs.",
}


def fetch_keep_awake_state(
    cfg: NetllmConfig, base: str | None = None, timeout: float = 3.0
) -> dict[str, Any] | None:
    """The live `keep_awake` status block, or None when no agent answers
    (or it predates the field)."""
    base = (base or listen_url(cfg.agent.listen)).rstrip("/")
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{base}/netllm/v1/status")
        if resp.status_code != 200:
            return None
        state = resp.json().get("keep_awake")
    except (httpx.HTTPError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def _print_state(state: dict[str, Any] | None, configured: str) -> None:
    if state is None:
        console.print(f"Keep awake: [cyan]{configured}[/] (configured)")
        console.print("[dim]Agent not running — nothing is held until it starts.[/]")
        limits = os_limits() if configured != "off" else []
    else:
        held = bool(state.get("held"))
        colour = "green" if held else ("yellow" if state.get("wanted") else "dim")
        console.print(f"[{colour}]{keep_awake_summary(state)}[/]")
        if state.get("backend"):
            console.print(
                f"[dim]Mechanism:[/] {state['backend']} ({state.get('platform', '')})"
            )
        limits = list(state.get("limits") or [])
        if not limits and state.get("mode") != "off":
            limits = os_limits()
    if limits:
        console.print("[dim]Still applies:[/]")
        for note in limits:
            console.print(f"  [dim]• {note}[/]")


def keep_awake(
    state: str = typer.Argument(
        "status",
        help="on (= while-serving) | always | off | status",
        show_default=True,
    ),
    config: Path | None = typer.Option(None, "--config"),
    url: str | None = typer.Option(None, "--url", help="Agent base URL"),
    as_json: bool = typer.Option(False, "--json", help="Emit the status block as JSON"),
) -> None:
    """Keep this computer awake while it serves models (agent.keep_awake).

    Uses the OS's own mechanism: an IOPMAssertion on macOS, a systemd-logind
    inhibitor lock on Linux, a power request on Windows. No admin rights.
    Lid-close and critical-battery sleep still apply; `status` says which.
    """
    key = state.strip().lower()
    cfg_path = _config_path_option(config)
    cfg = load_config(cfg_path) if cfg_path.is_file() else NetllmConfig()
    base = _normalize_agent_url(url) if url else listen_url(cfg.agent.listen)

    if key == "status":
        live = fetch_keep_awake_state(cfg, base)
        if as_json:
            typer.echo(
                json.dumps(live or {"mode": cfg.agent.keep_awake, "running": False})
            )
            return
        _print_state(live, cfg.agent.keep_awake)
        return

    mode = _STATE_ALIASES.get(key)
    if mode is None:
        print_error(
            "Invalid state",
            f"{state!r} — expected on, always, off or status.",
            hints=[f"[cyan]{k}[/]: {v}" for k, v in _MODE_HELP.items()],
        )
        raise typer.Exit(1)

    live: dict[str, Any] | None = None
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                f"{base.rstrip('/')}/netllm/v1/admin/config",
                json={"agent": {"keep_awake": mode}},
            )
        if resp.status_code == 403:
            print_error(
                "Agent refused the change",
                "Admin routes need a local client or the cluster token.",
                hints=["Run this on the machine itself, or edit its config file"],
            )
            raise typer.Exit(1)
        resp.raise_for_status()
        live = fetch_keep_awake_state(cfg, base)
    except httpx.HTTPError as exc:
        if url:
            print_error("Agent unreachable", f"{base}: {exc}")
            raise typer.Exit(1) from exc
        # No agent: edit the file; it applies at the next start.
        cfg.agent.keep_awake = mode  # type: ignore[assignment]
        save_config(cfg, cfg_path)
        console.print(f'Saved [cyan]agent.keep_awake = "{mode}"[/] to {cfg_path}')

    if as_json:
        typer.echo(json.dumps(live or {"mode": mode, "running": False}))
        return
    _print_state(live, mode)
