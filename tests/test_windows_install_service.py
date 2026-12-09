"""PATH rewriting in packaging/windows/install-service.ps1.

The script needs Administrator and writes the registry, so only its pure PATH
function runs here: it is lifted out of the file through PowerShell's parser.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "packaging"
    / "windows"
    / "install-service.ps1"
)
PWSH = shutil.which("pwsh")
APPS = r"C:\Users\u\AppData\Local\Microsoft\WindowsApps"
DIR = r"C:\netllm"

pytestmark = pytest.mark.skipif(PWSH is None, reason="needs PowerShell 7 (pwsh)")


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _updated_path(user_path: str) -> str:
    command = (
        "$ErrorActionPreference = 'Stop'; "
        "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
        f"{_quote(str(SCRIPT))}, [ref]$null, [ref]$null); "
        "$fn = $ast.Find({ param($n) "
        "$n -is [System.Management.Automation.Language.FunctionDefinitionAst] "
        "-and $n.Name -eq 'Get-UpdatedUserPath' }, $true); "
        "Invoke-Expression $fn.Extent.Text; "
        f"Get-UpdatedUserPath {_quote(user_path)} {_quote(DIR)}"
    )
    result = subprocess.run(
        [str(PWSH), "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return result.stdout.strip()


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # A default Windows user PATH: one entry and a trailing ";".
        (f"{APPS};", f"{APPS};{DIR}"),
        # Upgrading from the old zip: dropping Scripts\ leaves one entry.
        (f"{APPS};{DIR}\\Scripts", f"{APPS};{DIR}"),
        (f"{APPS};C:\\tools", f"{APPS};C:\\tools;{DIR}"),
        ("", DIR),
        (f"{APPS};{DIR}\\", f"{APPS};{DIR}\\"),
    ],
    ids=["fresh-default", "old-zip-upgrade", "several", "empty", "already-there"],
)
def test_user_path_keeps_every_entry_separate(before: str, after: str) -> None:
    assert _updated_path(before) == after
