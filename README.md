# Tor-only NanoGPT Kimi K3 TEE harness

A Claude Code harness pinned to NanoGPT's `TEE/kimi-k3` model at
`https://nano-gpt.com/api/v1`. Every external socket in the Claude process tree
is denied unless it goes through a locally verified Tor listener. Claude Code
telemetry, error reporting, feedback, surveys, update checks, OTel exporters,
remote account MCP servers, and the WebFetch hostname preflight are explicitly
disabled.

The launcher does not modify `~/.claude` or `~/.codex`. It uses an isolated
`.state/` directory and never writes the NanoGPT API key to disk. The real key
is held by a loopback-only bridge process and removed from Claude Code's
environment, so model-invoked shell commands cannot read it.

For implementation details and trust boundaries, see [ARCHITECTURE.md](ARCHITECTURE.md).
Security issues should follow [SECURITY.md](SECURITY.md); development and review
instructions are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Tor-only network boundary

The launcher fails closed. On every start it:

1. Tries `127.0.0.1:9150` (Tor Browser), then `127.0.0.1:9050` (Tor daemon), or
   the exact `KIMI_K3_TOR_PROXY` you supplied.
2. Makes a TLS request through that SOCKS listener and continues only if Tor
   Project's check endpoint returns `IsTor: true`.
3. Starts the bridge, Claude Code, and Claude's entire child process tree under
   a macOS sandbox that allows only loopback networking.
4. Sends NanoGPT hostnames to the SOCKS5 proxy rather than resolving them on the
   host. This is SOCKS5h behavior and prevents local DNS leakage.
5. Exports upper- and lower-case `ALL_PROXY`, `HTTP_PROXY`, and `HTTPS_PROXY`
   values for tools. A tool that ignores or cannot use the SOCKS proxy is
   blocked by the sandbox instead of falling back to clearnet.

Loopback is the only network exception; its intended peers are the local bridge
and Tor listener. There is no unverified-proxy or direct-network fallback.

## Why there is a local bridge

NanoGPT supports both Codex and Claude Code directly, but its current API docs
say GPU-TEE streaming is unavailable on both `/responses` and `/messages` and
must use `/chat/completions`. Current Codex only supports the Responses wire API,
and Claude Code normally uses streaming Messages. The included dependency-free
Python bridge translates:

```text
Claude Code  ->  Anthropic Messages on localhost
             ->  NanoGPT streaming Chat Completions
             ->  TEE/kimi-k3 (pinned by the bridge)
```

It translates text, images, tool definitions, tool calls/results, stop reasons,
usage, streaming SSE, and non-streaming responses. NanoGPT currently advertises
`TEE/kimi-k3` with tool calling, reasoning, vision, a 1,048,576-token context,
and a 65,535-token output limit.

## Requirements

- Python 3.10 or newer (standard library only)
- Claude Code (`claude` on `PATH`)
- macOS with `/usr/bin/sandbox-exec`
- Tor Browser running, or a local Tor daemon with a SOCKS listener
- A NanoGPT API key with balance/access to `TEE/kimi-k3`

## Setup and test

Either keep Tor Browser open (normally SOCKS port `9150`) or start a daemon. A
Homebrew installation normally listens on `9050`:

```sh
brew install tor
brew services start tor
```

Auto-detection is the default. To require one exact listener instead:

```sh
export KIMI_K3_TOR_PROXY=socks5h://127.0.0.1:9150
```

Keep the key out of shell history by reading it silently:

```sh
read -s NANOGPT_API_KEY
export NANOGPT_API_KEY
```

First run the catalog check. It begins by verifying Tor. With the key set, it
also requests a fresh attestation challenge and checks that NanoGPT echoes the
nonce:

```sh
./kimik3 --harness-doctor
```

Then run the explicit smoke test. This makes one small **billable** completion,
fetches its TEE signature payload, and checks that its signing address matches
the fresh attestation report:

```sh
./kimik3 --harness-smoke-test
```

Finally test the actual Claude Code protocol path:

```sh
./kimik3 -p 'Reply with exactly KIMI_K3_HARNESS_OK'
```

Start an interactive coding session with:

```sh
./kimik3
```

All normal Claude Code flags pass through. For example, to mirror an existing
trusted `ds4cc` launcher:

```sh
./kimik3 --dangerously-skip-permissions
```

That flag disables Claude's permission checks; only use it in a workspace you
trust. To put the harness on your `PATH` without breaking its relative files:

```sh
ln -s "$PWD/kimik3" "$HOME/bin/kimik3"
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `NANOGPT_API_KEY` | required | API credential; environment only |
| `NANOGPT_BASE_URL` | `https://nano-gpt.com/api/v1` | NanoGPT or an alternative compatible domain |
| `KIMI_K3_TOR_PROXY` | `auto` | Exact loopback `socks5h://` listener, or automatic verification of `9150`/`9050` |
| `KIMI_K3_REASONING_EFFORT` | `high` | `none`, `minimal`, `low`, `medium`, `high`, or `xhigh` |
| `KIMI_K3_STATE_DIR` | `.state` in this checkout | Isolated Claude sessions and local state |

The upstream model is deliberately not configurable: the bridge always replaces
the client-requested model with `TEE/kimi-k3`. This prevents Claude aliases,
subagents, or fallback settings from silently selecting a non-TEE model.

## Telemetry and privacy boundary

The launcher explicitly sets all current documented Claude Code opt-outs:

- `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`
- `DISABLE_TELEMETRY=1` and `DO_NOT_TRACK=1`
- `DISABLE_ERROR_REPORTING=1`
- `DISABLE_FEEDBACK_COMMAND=1` and survey disablement
- update and marketplace auto-install disablement
- all OTel exporters to `none`
- enhanced/beta telemetry inputs and inherited OTLP endpoints removed
- claude.ai account MCP servers disabled
- `skipWebFetchPreflight: true`, preventing WebFetch hostnames from being sent to
  `api.anthropic.com`

The OS sandbox is the backstop even if a future Claude Code release ignores an
opt-out: unexpected external connections are denied. This protects the network
route, but it does not make an identified NanoGPT account anonymous. NanoGPT can
still associate requests with the supplied API key, and Tor does not change the
provider's data-handling policy.

NanoGPT also warns that TEE does not by itself prove end-to-end confidentiality
or zero logging: plaintext may exist at its gateway or provider hops outside the
enclave. The bridge transforms streamed bytes, so it cannot preserve
byte-for-byte streaming signature verification. The smoke test uses a
non-streaming request and validates the attestation/signature linkage, but does
not perform Ethereum ECDSA recovery or independently validate vendor quotes.

## Local validation

```sh
python3 -m unittest discover -s tests -v
```

The test suite includes request/response/tool translation, remote-DNS SOCKS5h,
direct-socket denial, telemetry configuration, and an end-to-end test that runs
the installed Claude Code CLI against a local fake NanoGPT server. It does not
spend credits or contact NanoGPT.

## Sources checked

- [NanoGPT model catalog/API](https://docs.nano-gpt.com/api-reference/endpoint/models)
- [NanoGPT Chat Completions](https://docs.nano-gpt.com/api-reference/endpoint/chat-completion)
- [NanoGPT Responses limitations](https://docs.nano-gpt.com/api-reference/endpoint/responses)
- [NanoGPT TEE verification](https://docs.nano-gpt.com/api-reference/tee-verification)
- [NanoGPT Claude Code integration](https://docs.nano-gpt.com/integrations/claude-code)
- [NanoGPT Codex CLI integration](https://docs.nano-gpt.com/integrations/codex-cli)
- [Claude Code data usage and telemetry controls](https://code.claude.com/docs/en/data-usage)
- [Claude Code environment variables](https://code.claude.com/docs/en/env-vars)
- [Tor Project: checking SOCKS applications for DNS leaks](https://support.torproject.org/little-t-tor/troubleshooting/check-for-leaks/)
