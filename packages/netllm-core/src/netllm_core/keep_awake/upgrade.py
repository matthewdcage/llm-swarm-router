"""Carry the macOS app's old always-on behaviour into `agent.keep_awake`.

Up to 0.5.3.x the menu bar app kept the Mac awake whenever its agent ran, with
no setting. The setting that replaced it defaults to ``off``, so without this
an update alone would let a working peer fall asleep and leave the mesh.

"Was this Mac here before the setting existed?" is answerable only from the
file: every config written since carries the key (`save_config` dumps all
fields, and the app's first-run wizard writes it), so a missing key means an
older install. The answer is saved, so it is asked once, and turning the
setting off afterwards sticks.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from netllm_core.keep_awake.base import DELEGATE_ENV

if TYPE_CHECKING:
    from netllm_core.models import NetllmConfig


def keep_upgraded_mac_awake(
    config: NetllmConfig, path: Path, env: Mapping[str, str] | None = None
) -> bool:
    """Set `keep_awake = "always"` for an app-launched agent whose config
    predates the setting. Returns whether `config` changed; the caller saves.

    Only for an agent the app launched: one started by `netllm serve` or
    Homebrew never kept the Mac awake, so it has nothing to preserve.
    """
    env = os.environ if env is None else env
    if env.get(DELEGATE_ENV) != "macos-app":
        return False
    agent = tomllib.loads(path.read_text(encoding="utf-8")).get("agent")
    if isinstance(agent, dict) and "keep_awake" in agent:
        return False
    config.agent.keep_awake = "always"
    return True
