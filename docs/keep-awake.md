# Keep this computer awake while serving models

A peer that falls asleep drops out of the mesh: its models vanish from routing until someone wakes it. **Keep awake** (`agent.keep_awake`) holds the operating system's own "don't idle-sleep" lock while this machine serves models. It's off by default on a new install; a Mac updated from 0.5.3.x [stays awake as before](#macos).

## Turn it on

| Surface | How |
|---------|-----|
| macOS menu bar | Popover → **Keep this Mac awake while serving** (or right-click → **Keep Mac Awake While Serving**) |
| macOS Settings | **Network → Agent → Keep this Mac awake**: Off / While serving / Always |
| Web dashboard | **Network → This node → Keep this computer awake** |
| CLI | `netllm keep-awake on` · `netllm keep-awake always` · `netllm keep-awake off` · `netllm keep-awake status` |
| Config | `[agent] keep_awake = "off" \| "while_serving" \| "always"` |

Changes apply immediately: no restart. With no agent running, `netllm keep-awake on` writes the config file, and the setting applies when the agent starts.

## Modes

| Mode | Holds the lock |
|------|----------------|
| `off` (default) | Never. The machine sleeps as its power settings say. |
| `while_serving` (`on`) | While at least one local engine (oMLX, Ollama, LM Studio, vLLM, …) is running. An engine too busy to answer its health check still counts. If no local engine is up, this machine has nothing to serve, so it's allowed to sleep. The lock comes back within about 5 seconds of an engine starting. |
| `always` | For as long as the agent runs, whether or not an engine is up. |

The lock is released when the agent stops, when you quit the macOS app, and when you switch the setting off. Every OS also drops it automatically if the agent process exits or crashes, so a crash can't leave a machine pinned awake.

## What each OS guarantees

None of these need administrator rights, and none shows a consent prompt.

### macOS

**Mechanism:** two IOKit power assertions named `netllm keep-awake: serving LAN inference requests`:

- `PreventUserIdleSystemSleep` stops idle sleep, on battery and on AC.
- `PreventSystemSleep` also keeps the Mac running when the display sleeps. macOS honours it on AC power only.

The menu bar app holds them itself, for the agent it launched. An agent started some other way (`netllm serve`, Homebrew `brew services`) holds its own.

**Still sleeps when:**

- **The lid closes.** No app can prevent lid-closed sleep on a MacBook unless it's in clamshell mode (external display, keyboard or mouse, and power connected). netllm reports this when it applies.
- **The battery runs low.** On battery, only idle sleep is prevented.
- **You choose Sleep** from the Apple menu, or press the power button.

**Also reported:** Low Power Mode (the Mac stays awake but serves more slowly) and `pmset disablesleep` (set outside netllm; the Mac then never sleeps, even with the lid closed). netllm never changes `pmset` settings. `disablesleep` needs `sudo` and applies system-wide.

**Verify:** `pmset -g assertions | grep netllm`

**Upgrading from 0.5.3.x:** older versions of the app always prevented idle sleep while the agent ran, with no setting. A Mac updated from one of those versions keeps that behaviour: the first time the updated app starts its agent, it saves `keep_awake = "always"`, because the config has no `keep_awake` line yet. Switch it off in the popover, Settings or with `netllm keep-awake off`, and it stays off. New installs start with it off. An agent started without the app (`netllm serve`, Homebrew) never kept the Mac awake, so nothing changes for it.

### Linux

**Mechanism:** a systemd-logind inhibitor lock (`what=sleep:idle`, `mode=block`, `who=netllm`). The agent takes it through `org.freedesktop.login1.Manager.Inhibit` on the system D-Bus. If the bus isn't reachable, it falls back to `systemd-inhibit`, bound to the agent's PID.

**Who may take it:** polkit decides, through `org.freedesktop.login1.inhibit-block-sleep` and `inhibit-block-idle`. Stock policy allows it for a user with a local login session, active or inactive. That covers `systemctl --user` services of a user who is logged in. A user with lingering enabled but no session at all can be refused. `netllm keep-awake status` and `netllm doctor` then say `denied` and quote polkit's message. To allow it, add a polkit rule granting those two actions to the service user. With no logind (some containers or minimal systems), the status says `no_service`.

**Still sleeps when:**

- **The lid closes.** By default logind ignores inhibitor locks for the lid switch (`LidSwitchIgnoreInhibited=yes`). To serve with the lid shut, set `HandleLidSwitch=ignore` (and `HandleLidSwitchExternalPower=ignore`) in `/etc/systemd/logind.conf`.
- **The battery is critical.** UPower's critical action still suspends or hibernates.
- **Root forces it,** for example `systemctl suspend -i`.

GNOME and KDE respect the lock for automatic suspend.

**Verify:** `systemd-inhibit --list | grep netllm`

### Windows

**Mechanism:** a power request (`PowerCreateRequest` + `PowerSetRequest(PowerRequestSystemRequired)`) with the reason "Serving LAN inference requests". It works from an interactive `netllm serve` and from the `NetllmAgent` service.

**Still sleeps when:**

- **The lid closes, or the power button is pressed.** Windows follows the power plan for these. Set the lid action to *Do nothing* to serve with the lid shut.
- **A Modern Standby laptop on battery** turns its screen off. It may still enter standby.
- **The battery is critical.**

**Verify:** `powercfg /requests` (admin prompt) lists netllm under `SYSTEM` as `PROCESS` or `SERVICE`.

## Status and troubleshooting

`GET /netllm/v1/status` carries a `keep_awake` block, also in each heartbeat, so peers can see it:

```json
"keep_awake": {
  "mode": "while_serving", "wanted": true, "held": true, "serving": true,
  "platform": "linux", "backend": "logind",
  "holder": "logind inhibitor (sleep:idle, block) fd 23",
  "since": 1765400000.0, "error_code": "", "reason": "",
  "limits": ["Closing the lid still suspends: …"]
}
```

| `error_code` | Meaning |
|--------------|---------|
| `denied` | The OS refused (polkit on Linux). The agent retries once a minute, and right away when you change the setting. |
| `no_service` | The OS service is missing (no logind or system bus). |
| `unsupported` | No mechanism for this OS. |
| `delegate_missing` | macOS: the agent is waiting for the menu bar app to take the assertion (normally a few seconds). |
| `api_error` | The call failed for another reason; `reason` has the details. |

`netllm doctor` and the dashboard's **Doctor** page show two rows: `agent.keep_awake` (holding or not, and why) and `agent.keep_awake_limits` (what the OS still does). A refused lock is a warning, not an error: the agent keeps serving, it just may sleep.
