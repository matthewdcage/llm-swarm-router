"""Keep this computer awake while it serves models (`agent.keep_awake`).

One OS-native hold per agent, taken and dropped by
:class:`~netllm_core.keep_awake.manager.KeepAwakeManager`:

=========  =====================================================  ===========
OS         mechanism                                              module
=========  =====================================================  ===========
macOS      IOPMAssertion PreventUserIdleSystemSleep +             ``macos``
           PreventSystemSleep (or the menubar app holds them)
Linux      systemd-logind inhibitor lock "sleep:idle", block      ``linux``
           (D-Bus; `systemd-inhibit` fallback)
Windows    PowerCreateRequest + PowerRequestSystemRequired        ``windows``
=========  =====================================================  ===========

No mechanism needs admin rights. Every one is released by the OS when the
process exits, so a crash cannot leave a machine pinned awake. User docs:
``docs/keep-awake.md``.
"""

from __future__ import annotations

from typing import Any

from netllm_core.doctor_checks import doctor_check
from netllm_core.keep_awake.base import (
    DELEGATE_ENV,
    KEEP_AWAKE_MODES,
    KEEP_AWAKE_WHY,
    MACOS_ASSERTION_NAME,
    KeepAwakeError,
    KeepAwakeMode,
    PowerBackend,
)
from netllm_core.keep_awake.manager import (
    KeepAwakeManager,
    default_backend,
    os_limits,
    platform_key,
    wanted_for,
)
from netllm_core.keep_awake.upgrade import keep_upgraded_mac_awake

__all__ = [
    "DELEGATE_ENV",
    "KEEP_AWAKE_MODES",
    "KEEP_AWAKE_WHY",
    "MACOS_ASSERTION_NAME",
    "KeepAwakeError",
    "KeepAwakeManager",
    "KeepAwakeMode",
    "PowerBackend",
    "default_backend",
    "keep_awake_doctor_checks",
    "keep_awake_summary",
    "keep_upgraded_mac_awake",
    "os_limits",
    "platform_key",
    "wanted_for",
]

_MODE_LABEL = {
    "off": "off",
    "while_serving": "on while serving",
    "always": "always on while the agent runs",
}


def keep_awake_summary(state: dict[str, Any]) -> str:
    """One line for `netllm status`, the CLI and doctor."""
    mode = str(state.get("mode") or "off")
    label = _MODE_LABEL.get(mode, mode)
    if mode == "off":
        return "Keep awake: off"
    if state.get("held"):
        holder = state.get("holder") or state.get("backend") or "this agent"
        return f"Keep awake: {label} — holding ({holder})"
    reason = state.get("reason") or "not held"
    return f"Keep awake: {label} — not holding: {reason}"


def keep_awake_doctor_checks(state: dict[str, Any] | None) -> list[dict[str, Any]]:
    """`agent.keep_awake` + `agent.keep_awake_limits` rows, for both
    `netllm doctor` and `/netllm/v1/doctor`. Always exactly these two ids.

    `state` is a status `keep_awake` block; None means no running agent
    answered, which is reported rather than guessed at.
    """
    if state is None:
        return [
            doctor_check(
                "agent.keep_awake",
                ok=True,
                title="Keep awake: agent not running",
                detail="Nothing is held while the agent is stopped.",
            ),
            doctor_check(
                "agent.keep_awake_limits",
                ok=True,
                title="Keep awake limits: agent not running",
            ),
        ]
    mode = str(state.get("mode") or "off")
    held = bool(state.get("held"))
    wanted = bool(state.get("wanted"))
    blocked = wanted and not held and state.get("error_code") not in ("", None)
    if mode == "off":
        detail = (
            "This computer may idle-sleep and drop out of the mesh. Turn it on "
            "with `netllm keep-awake on` if it should keep serving."
        )
    elif blocked:
        detail = f"Keep awake could not be held: {state.get('reason')}"
    else:
        detail = str(state.get("holder") or state.get("reason") or "")
    rows = [
        doctor_check(
            "agent.keep_awake",
            ok=not blocked,
            # A refused hold is advisory: the agent still serves, it just may
            # sleep. warn keeps it out of `issues` and top-level `ok`, and a
            # warn row's `detail` is its legacy note string.
            severity="warn",
            title=keep_awake_summary(state),
            detail=detail,
            fix="See docs/keep-awake.md for what each OS allows" if blocked else "",
            action=(
                {
                    "kind": "config_patch",
                    "label": "Turn keep-awake off",
                    "endpoint": "/netllm/v1/admin/config",
                    "method": "POST",
                    "params": {"agent": {"keep_awake": "off"}},
                }
                if blocked
                else None
            ),
        )
    ]
    limits = [str(n) for n in state.get("limits") or [] if n]
    rows.append(
        doctor_check(
            "agent.keep_awake_limits",
            # Advisory: what the OS still does while the hold is taken.
            ok=not limits,
            severity="warn",
            title=(
                "What this OS still does while kept awake"
                if limits
                else "No OS limits detected for keep-awake"
                if mode != "off"
                else "Keep awake is off (no limits to report)"
            ),
            detail=" ".join(limits),
        )
    )
    return rows
