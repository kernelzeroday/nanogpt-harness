# Security policy

## Reporting a vulnerability

Please do not open a public issue for a suspected route leak, credential leak,
sandbox bypass, or telemetry regression. Use GitHub's private vulnerability
reporting for this repository:

`https://github.com/kernelzeroday/nanogpt-harness/security/advisories/new`

Include the macOS version, Claude Code version, Tor distribution and SOCKS port,
the command used, observed destinations, and a minimal reproduction. Remove API
keys, prompts, account identifiers, Tor exit addresses, and other secrets from
the report.

## Supported version

Security fixes are made on the latest `main` branch. This project currently has
no separately supported release branches.

## Security properties under test

- Startup refuses an absent or unverified Tor listener.
- The NanoGPT destination hostname is resolved through SOCKS5, not host DNS.
- Direct external sockets from the Claude process tree are denied by the macOS
  sandbox.
- The NanoGPT API key is not present in Claude Code's environment.
- The upstream model is pinned to `TEE/kimi-k3`.
- Claude Code telemetry, error reporting, feedback, surveys, update traffic,
  remote account MCP servers, WebFetch preflight, and OTel exporters are
  disabled.

These properties do not promise anonymity from NanoGPT, guarantee provider-side
data retention, validate the TEE vendor evidence, or isolate the harness from
other services already listening on local loopback.

## Local verification

Run the offline suite before reporting a regression:

```sh
ruff check .
ruff format --check .
mypy src tests
sh -n kimik3
python3 -m unittest discover -s tests -v
```

Then, with Tor running, execute the non-billable portion of the live doctor:

```sh
env -u NANOGPT_API_KEY ./kimik3 --harness-doctor
```

Never place a real API key in a bug report, test fixture, command-line argument,
tracked shell file, or captured network trace.
