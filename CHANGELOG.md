# Changelog

All notable changes are documented here.

## Unreleased

### Added

- Claude Code harness pinned to NanoGPT `TEE/kimi-k3`.
- Local Anthropic Messages to streaming Chat Completions bridge.
- Text, image, tool call/result, SSE, usage, stop reason, and error translation.
- Compatibility handling for Anthropic `system` role messages.
- Startup verification of local Tor Browser or daemon SOCKS listeners.
- Dependency-free SOCKS5h HTTP(S) transport with proxy-side DNS resolution.
- Fail-closed macOS sandbox for Claude, its child tools, and the bridge.
- Explicit Claude Code telemetry, error, survey, feedback, updater, marketplace,
  remote MCP, WebFetch preflight, and OTel disablement.
- Catalog, TEE attestation, completion, and signature-linkage diagnostics.
- Offline protocol, security-boundary, static, and real-Claude-CLI tests.
