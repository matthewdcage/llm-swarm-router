# Linux install: netllm

Install the mesh router as a background **systemd user service** or run from source.

**Troubleshooting:** [linux-troubleshooting.md](linux-troubleshooting.md) · **All platforms:** [platform-matrix.md](platform-matrix.md)

## Package install (recommended)

Download from [GitHub Releases](https://github.com/matthewdcage/llm-swarm-router/releases/latest) (e.g. [v0.2.3.5](https://github.com/matthewdcage/llm-swarm-router/releases/tag/v0.2.3.5), **alpha** packages for Linux):

| Asset | Install |
|-------|---------|
| `netllm_*_amd64.deb` | `sudo apt install ./netllm_*_amd64.deb` |
| `netllm-*.rpm` | `sudo dnf install ./netllm-*.rpm` |

Example (replace version as needed):

```bash
sudo apt install ./netllm_0.5.3.0_amd64.deb
# or
sudo dnf install ./netllm-0.5.3.0-1.x86_64.rpm
```

The packages carry their own Python under `/usr/lib/netllm/python`, so no system Python is needed. They install on any x86_64 glibc distro (tested on Ubuntu 22.04/24.04, Debian 12, Fedora 41 and Rocky 9). Packages up to **v0.5.2.0** were broken: `netllm` failed with `required file not found` or `bad interpreter`, because the launcher named the CI build machine's path. Installing a newer package over one of those upgrades it in place.

**Updates:** the dashboard's Preferences page (and `GET /netllm/v1/update/check`) shows when a newer release exists and links the right package for this machine (.deb where `dpkg` is present, otherwise .rpm), its SHA256, and the install command. Download it and run that command. It ends in `systemctl --user try-restart netllm`, because the package does not restart the user unit itself: until it restarts, a running agent keeps serving the old version. If you run `netllm serve` by hand instead, restart it yourself. For the first minutes after a release, while its packages are still being built, the page says the download is being prepared.

Create config and enable the agent:

```bash
netllm init
systemctl --user daemon-reload
systemctl --user enable --now netllm
netllm status
```

Logs: `journalctl --user -u netllm -f` and `~/.local/state/netllm/logs/agent.log`

**Status:** `netllm status` · dashboard http://127.0.0.1:11400/ui/

**Strata (optional local engine):** Linux defaults include discovery for [Strata](strata-integration.md) on port 8080 when `strata` is in `[discovery].providers`.

**Basalt (optional local engine):** Linux-only discovery for [Basalt](basalt-integration.md) on port 8080 when `basalt` is in `[discovery].providers`.

## Source install (development)

```bash
git clone https://github.com/matthewdcage/llm-swarm-router.git
cd llm-swarm-router
uv sync
./netllm init
./netllm serve
```

Default discovery on Linux probes **Ollama** (`:11434`), **LM Studio** (`:1234`), and **vLLM** (`:8000`). oMLX is macOS-only but can be added manually to `discovery.providers`.

## LAN swarm

**Guided:** start a swarm or join one — both write LAN bind, cluster token, and load-spreading config for you:

```bash
./netllm init --swarm                      # first machine; prints the join command
./netllm join http://<host>:11400 --token <t>   # every other machine
./netllm serve
./netllm peers
```

**Manual** (existing config): `./netllm serve --host 0.0.0.0` then `./netllm peers`.

mDNS uses Avahi via `python-zeroconf`. If browse is empty, `./netllm doctor` prints firewall fixes (`firewalld`: `sudo firewall-cmd --permanent --add-service=mdns --add-port=11400/tcp && sudo firewall-cmd --reload`; `ufw`: `sudo ufw allow 5353/udp && sudo ufw allow 11400/tcp`). LAN-bound agents also auto-run one subnet scan when mDNS finds no peers within 10s; static peers in `config.toml` and `netllm peers --subnet-scan` still work.

## Wire editors

```bash
netllm env   # print export lines (same as dashboard Copy client env)
export OPENAI_BASE_URL=http://127.0.0.1:11400/v1
export OPENAI_API_KEY=netllm-local
export ANTHROPIC_BASE_URL=http://127.0.0.1:11400
export ANTHROPIC_API_KEY=netllm-local
```

Platform overview: [platform-matrix.md](platform-matrix.md) · Troubleshooting: [linux-troubleshooting.md](linux-troubleshooting.md)

See [editor-integration.md](editor-integration.md).
