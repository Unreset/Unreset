All three platform packages include the seven adapters and Operit 2 plugin. On Linux, download the matching connectors and plugin after signing into your own role page. On Windows or Mac, open Apps & Roles → Operit phone connection for the reachable HTTPS address, token, plugin and guide. Follow the bundled README.md for computer adapters (Python 3.11+); no Python is needed on the phone.

# Unreset client adapters

Windows x64, Apple silicon macOS and self-hosted Linux x64 · Unreset 1.2.1

[Review options by client](../FEATURES.md) · [简体中文](README.zh-CN.md) · [Developer guide](../developer/README.md) · [Interface](../developer/ADAPTER_SPEC.md) · [Contribute](../CONTRIBUTING.md)

Choose a client to trace a callback or fix an integration. For a new client, start with the [minimal adapter](../developer/template/adapter.py). Feed a fictional memory into the context before an answer, then connect your client's actual event.

| Client | Source available here | Start here |
|---|---|---|
| [Codex](codex/README.md) | MCP, native events, notifications, rollout branches and usage samples | [entry.py](codex/entry.py) |
| [Claude Code](claude-code/README.md) | Tool events, transcript branches, compaction callbacks and status line | [entry.py](claude-code/entry.py) · [idle.py](claude-code/idle.py) |
| [DeepSeek Harness](dsh/README.md) | Cordis registration, original messages, tool routing and compression callbacks | [plugin.mjs](dsh/plugin.mjs) · [idle.mjs](dsh/idle.mjs) |
| [Antigravity](antigravity/README.md) | Journal reads, desktop context, native tool events, ACP messages and delivery UI | [antigravity_host.py](antigravity/antigravity_host.py) |
| [Hermes](hermes/README.md) | Provider registration, session callbacks, host changes, configuration and launch | [provider/host_events.py](hermes/provider/host_events.py) |
| [Gemini App](gemini-app/README.md) | Local service, role binding, OAuth discovery and shared Local Shell MCP | [transport.py](gemini-app/transport.py) |
| [Gemini Web CLI](gemini-web-cli/README.md) | Browser session, shared MCP connection, source capture, CLI and callbacks | [bridge/features/native_review.py](gemini-web-cli/bridge/features/native_review.py) |

## Windows and Mac

All seven clients share one source tree. Look up the installed file in the [Windows x64](FILES.csv) or [Apple silicon Mac](FILES.macos.csv) map. Edit the file under `public_path`. The `product_path` column gives its location in the shipped package. Identical files share a source path. Each client’s `macos/` directory holds only files with different bytes, including line-ending differences.

For example, Gemini Web CLI shares [transcript checks](gemini-web-cli/bridge/features/native_review_source.py) across both platforms. Process management differs on [Windows](gemini-web-cli/service.py) and [Mac](gemini-web-cli/macos/service.py). The product supplies the offline Mac dependencies.

Run `python -IB developer/tests/check_maps.py` from the repository root to verify both maps. Include the platform and client version you tested with your patch.

## Try it offline

From the repository root, use Python 3.11 or later. Install Node.js 20 or later for the DeepSeek Harness test.

```sh
python -IB developer/template/adapter.py --mode auto "When do we release?"
python -IB developer/tests/check.py
```

Offline examples use fictional data and require no purchase or account. Full operation needs the host application, the matching commercial Unreset runtime and product resources. See [scope](SCOPE.md), [file map](FILES.csv) and [third-party notices](THIRD_PARTY.md). Original adapter code is available under [Apache-2.0](LICENSE). Third-party code keeps its respective license.

[Community clients](community/README.md) · [AI handoff](../developer/AI_HANDOFF.md)
