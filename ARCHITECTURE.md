# Architecture and security model

This document describes how the harness routes requests, translates protocols,
and enforces its privacy boundary. The source code remains authoritative.

## Design goals

- Run Claude Code against NanoGPT's `TEE/kimi-k3` model.
- Use NanoGPT's streaming `/chat/completions` endpoint even though Claude Code
  speaks the Anthropic Messages protocol.
- Route every permitted external connection through a verified local Tor SOCKS
  listener, including DNS resolution.
- Fail closed when Tor is absent, unverified, or unusable.
- Keep the real NanoGPT key outside Claude Code and its tool subprocesses.
- Disable Claude Code's documented nonessential traffic and telemetry paths.

This is not an anonymity system for the NanoGPT account. NanoGPT can associate
requests with the API key, and the account or prompt content may be identifying.

## Process topology

```text
                         macOS loopback-only sandbox
                    +-----------------------------------+
                    |                                   |
Claude Code --------+--> 127.0.0.1:<ephemeral>          |
  | tools/children  |      Anthropic-to-Chat bridge     |
  |                 |               |                   |
  +-- proxy env ----+---------------+                   |
                    |               v                   |
                    |     127.0.0.1:9150 or :9050       |
                    |          Tor SOCKS listener       |
                    +---------------+-------------------+
                                    |
                                    v
                              Tor network
                                    |
                                    v
                    https://nano-gpt.com/api/v1
                                    |
                                    v
                              TEE/kimi-k3
```

The sandbox permits loopback sockets and denies all other socket operations.
The bridge performs its own SOCKS5 handshake, so its critical upstream path does
not depend on application-wide proxy-variable support.

## Startup sequence

1. `kimik3` exports telemetry, error-reporting, feedback, survey, update, remote
   MCP, and OTel opt-outs before invoking any Claude command.
2. `tor_guard.py` tests the configured loopback SOCKS listener from inside the
   network sandbox. It continues only when Tor Project's HTTPS check reports
   `IsTor: true`.
3. The verified proxy is exported through upper- and lower-case `ALL_PROXY`,
   `HTTP_PROXY`, and `HTTPS_PROXY`. `NO_PROXY` contains only loopback names.
4. The NanoGPT key is removed from the launcher environment and passed to the
   bridge through a one-line stdin pipe.
5. The bridge binds an ephemeral loopback port. It receives the real key but
   never logs request bodies or authorization headers.
6. Claude receives only a harmless local token and a loopback
   `ANTHROPIC_BASE_URL`. The bridge, Claude, and Claude's descendants all run
   under `config/tor-only.sb`.
7. On exit, the launcher terminates the bridge and removes its temporary runtime
   directory.

## Security invariants

### Model pinning

The bridge ignores the client-supplied model and writes `TEE/kimi-k3` into every
upstream request. Claude aliases, subagents, or fallback model settings cannot
select another upstream model through this bridge.

### Key isolation

The real `NANOGPT_API_KEY` exists in the parent shell initially and then only in
bridge memory. Claude Code sees `local-kimi-k3-bridge` as its Anthropic token.
Model-invoked Bash commands and tool servers therefore cannot read the NanoGPT
credential from their environment.

### Verified Tor with no clearnet fallback

Only `socks5h://` URLs on loopback are accepted. The default candidates are Tor
Browser's `127.0.0.1:9150` and a Tor daemon's `127.0.0.1:9050`. A listening port
is insufficient: Tor Project must identify the route as Tor at startup.

The bridge passes the destination hostname to the SOCKS5 proxy using address
type `DOMAINNAME`. Host DNS is not consulted for NanoGPT. TLS certificate and
hostname validation occur after the Tor connection is established.

The macOS sandbox is a second, independent layer. If Claude, a child tool, or
the bridge attempts a direct external socket, the kernel denies it. Software
that cannot use the exported SOCKS proxy fails rather than switching to direct
network access.

### Telemetry controls

The launcher sets both Claude Code's aggregate
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` control and its individual
telemetry, error, feedback, survey, updater, marketplace, and OTel controls. It
removes inherited telemetry-enabling flags and collector endpoints. Claude.ai
account MCP servers are disabled, and `skipWebFetchPreflight` prevents the
separate Anthropic hostname preflight.

The sandbox remains the enforcement backstop if a future Claude release adds or
ignores an application-level opt-out.

## Protocol translation

Claude Code sends `POST /v1/messages` to the local bridge. The bridge translates
the request to NanoGPT's `POST /chat/completions`:

| Anthropic Messages | OpenAI-compatible Chat Completions |
| --- | --- |
| top-level `system` and `role: system` messages | one leading `role: system` message |
| user text/image blocks | user text or image content parts |
| assistant `tool_use` blocks | assistant `tool_calls` |
| user `tool_result` blocks | `role: tool` messages |
| Anthropic tool schemas | function tool schemas |
| `tool_choice` | compatible Chat Completions choice |
| stop sequences | `stop` |

The bridge pins `parallel_tool_calls` to `false` for predictable Claude tool-loop
behavior and supplies the configured reasoning effort.

For streaming responses, it translates OpenAI-compatible SSE chunks into
Anthropic `message_start`, content-block, `message_delta`, and `message_stop`
events. Text and fragmented tool-call arguments are streamed incrementally.
Non-streaming responses, token usage, stop reasons, errors, and request IDs are
also converted.

Claude Code's non-streaming fallback is disabled because retrying a failed
stream in another mode can duplicate model output or tool execution.

## TEE checks

`--harness-doctor` checks the live model catalog and, when an API key exists,
requests an attestation using a fresh random nonce. `--harness-smoke-test` adds a
small billable completion, obtains its response-signature payload, and compares
the signing address with the attestation.

The harness does not independently validate NVIDIA/Intel evidence or perform
Ethereum ECDSA recovery. Streaming translation also prevents byte-for-byte
verification of the final transformed stream.

## Trust boundaries and limitations

- macOS and `sandbox-exec` are required for the fail-closed external-socket
  guarantee. The launcher refuses to run without them.
- Loopback is allowed because Claude, the bridge, and Tor must communicate. A
  hostile pre-existing local service is outside this harness's isolation model.
- Tor hides the source route from NanoGPT's network edge, but the API key,
  account, prompts, tool traffic, and timing can still identify or correlate a
  user.
- Tor does not alter NanoGPT's logging policy or prove that plaintext exists
  only inside a TEE.
- Third-party Claude tools may not support SOCKS proxy variables. The intended
  behavior is failure, not clearnet fallback.
- `sandbox-exec` is an Apple-deprecated interface. Each supported macOS/Claude
  upgrade should rerun the complete regression suite and live doctor check.

## Validation layers

The tests cover request/response translation, the system-role compatibility
regression, streamed tool loops through the installed Claude CLI, SOCKS5 domain
forwarding, rejection of unsafe proxy URLs, direct external-socket denial, and
presence of privacy controls. The live doctor additionally proves that the
currently running listener is recognized as Tor and that NanoGPT still lists
the pinned model with tool support.
