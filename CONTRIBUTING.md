# Contributing

Changes are welcome, especially compatibility fixes backed by captured protocol
shapes that have been scrubbed of prompts, credentials, and account data.

## Development requirements

- macOS with `sandbox-exec`
- Python 3.10 or newer
- `ruff` and `mypy` for static checks
- Claude Code for the optional real-CLI integration test
- Tor only for live doctor or smoke checks

The source and offline tests use only Python's standard library. Install the
development tools in an isolated environment if they are not already present:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

## Required checks

```sh
ruff check .
ruff format --check .
mypy src tests
sh -n kimik3
python3 -m unittest discover -s tests -v
```

The test suite must never contact NanoGPT, use a real API key, depend on a live
Tor circuit, or spend credits. The launcher integration test substitutes a fake
upstream and a test-only sandbox command inside its temporary directory.

Live validation is a separate manual step:

```sh
env -u NANOGPT_API_KEY ./kimik3 --harness-doctor
```

The billable `--harness-smoke-test` must only be run deliberately with the API
key supplied through the environment.

## Security review checklist

Network or launcher changes should preserve all of these invariants:

- No direct external socket is permitted from Claude or its descendants.
- No local DNS lookup is performed for an upstream hostname.
- Tor verification occurs before any Claude invocation that could communicate.
- The real NanoGPT key never enters Claude's environment or logs.
- User/model input cannot change the pinned upstream model.
- Error handling never retries through a direct or unverified route.
- New Claude telemetry or preflight controls are explicitly disabled and
  protected by a regression test.

Add a focused regression test for every compatibility or security bug. Do not
weaken the sandbox to make a third-party network tool work; add a Tor-safe route
or allow that tool to fail closed.

## Style

- Keep the runtime dependency-free.
- Format and lint Python with Ruff.
- Type-check all source and tests with mypy.
- Keep shell code POSIX-compatible (`/bin/sh`).
- Avoid logging request bodies, headers, prompts, tool arguments, API keys, or
  Tor exit addresses.
