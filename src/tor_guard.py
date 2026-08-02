"""Select a SOCKS5h listener only after Tor Project confirms it is Tor."""

from __future__ import annotations

import argparse
import json
import os
import sys

from tor_http import TorProxy, TorTransportError, open_url

CHECK_URL = "https://check.torproject.org/api/ip"
DEFAULT_CANDIDATES = (
    "socks5h://127.0.0.1:9150",
    "socks5h://127.0.0.1:9050",
)


def verify_proxy(proxy_url: str, timeout: float = 15) -> str:
    proxy = TorProxy.parse(proxy_url)
    with open_url(
        "GET",
        CHECK_URL,
        proxy.as_url(),
        headers={"Accept": "application/json"},
        timeout=timeout,
    ) as response:
        if response.status != 200:
            raise TorTransportError(f"Tor check returned HTTP {response.status}")
        result = json.loads(response.read())
    if not isinstance(result, dict) or result.get("IsTor") is not True:
        raise TorTransportError("Tor Project did not identify this proxy as Tor")
    return proxy.as_url()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy", default=os.environ.get("KIMI_K3_TOR_PROXY", "auto"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    candidates = DEFAULT_CANDIDATES if args.proxy == "auto" else (args.proxy,)
    for candidate in candidates:
        try:
            verified = verify_proxy(candidate)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"Tor check failed for {candidate}: {exc}", file=sys.stderr)
            continue
        print(verified)
        return 0
    print(
        "error: no configured SOCKS listener was verified as Tor; refusing network access",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
