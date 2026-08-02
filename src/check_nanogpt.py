#!/usr/bin/env python3
"""Check NanoGPT Kimi K3 availability, attestation, and a tiny completion."""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import secrets
import sys
import time
from typing import Any
from urllib.parse import urlencode

from tor_http import open_url


def request_json(
    method: str,
    url: str,
    tor_proxy: str,
    api_key: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        headers["Content-Type"] = "application/json"
    try:
        with open_url(
            method,
            url,
            tor_proxy,
            headers=headers,
            body=data,
            timeout=timeout,
        ) as response:
            status = response.status
            raw = response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"could not reach {url}: {exc}") from exc
    if status >= 400:
        detail = raw.decode("utf-8", "replace")[:1000]
        raise RuntimeError(f"HTTP {status} from {url}: {detail}")
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"non-JSON response from {url}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"unexpected JSON response from {url}")  # noqa: TRY004
    return value


def check_catalog(
    base_url: str, model: str, api_key: str | None, tor_proxy: str
) -> dict[str, Any]:
    listing = request_json(
        "GET", f"{base_url.rstrip('/')}/models?detailed=true", tor_proxy, api_key
    )
    catalog = listing.get("data", [])
    if not isinstance(catalog, list):
        raise RuntimeError(  # noqa: TRY004 - malformed remote response
            "NanoGPT's model catalog has an unexpected shape"
        )
    matches: list[dict[str, Any]] = [
        item for item in catalog if isinstance(item, dict) and item.get("id") == model
    ]
    if not matches:
        raise RuntimeError(f"{model} is not present in NanoGPT's current model catalog")
    entry = matches[0]
    capabilities = entry.get("capabilities") or {}
    if not capabilities.get("tool_calling"):
        raise RuntimeError(
            f"{model} is listed but does not currently advertise tool calling"
        )
    print(
        "catalog: OK "
        f"({model}, context={entry.get('context_length', 'unknown')}, "
        f"max_output={entry.get('max_output_tokens', 'unknown')}, tools=yes)"
    )
    return entry


def check_attestation(
    base_url: str, model: str, api_key: str, tor_proxy: str
) -> dict[str, Any]:
    nonce = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    query = urlencode({"model": model, "nonce": nonce})
    report = request_json(
        "GET",
        f"{base_url.rstrip('/')}/tee/attestation?{query}",
        tor_proxy,
        api_key,
    )
    if report.get("nonce") != nonce:
        raise RuntimeError("TEE attestation response did not echo the challenge nonce")
    signing_address = report.get("signing_address")
    if not signing_address:
        raise RuntimeError("TEE attestation response has no signing_address")
    evidence = (
        "NVIDIA"
        if report.get("nvidia_payload")
        else "Intel"
        if report.get("intel_quote")
        else "unknown"
    )
    print(
        f"attestation: challenge nonce echoed; signing address present; evidence={evidence}"
    )
    return report


def smoke_completion(
    base_url: str, model: str, api_key: str, tor_proxy: str
) -> dict[str, Any]:
    result = request_json(
        "POST",
        f"{base_url.rstrip('/')}/chat/completions",
        tor_proxy,
        api_key,
        {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with exactly: KIMI_K3_OK"}],
            "max_tokens": 64,
            "reasoning_effort": "minimal",
            "stream": False,
            "include_usage": True,
        },
        timeout=800,
    )
    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError("smoke completion returned no choices")
    message = choices[0].get("message") or {}
    content = str(message.get("content") or "").strip()
    request_id = str(result.get("id") or "")
    if not request_id:
        raise RuntimeError("smoke completion returned no request id")
    usage = result.get("usage") or {}
    print(
        f"completion: OK (request_id={request_id}, "
        f"prompt_tokens={usage.get('prompt_tokens', 'unknown')}, "
        f"completion_tokens={usage.get('completion_tokens', 'unknown')})"
    )
    print(f"response: {content[:200] or '<empty final content>'}")
    return result


def check_signature(
    base_url: str,
    model: str,
    api_key: str,
    request_id: str,
    signing_address: str,
    tor_proxy: str,
) -> None:
    query = urlencode({"model": model, "signing_algo": "ecdsa"})
    last_error: Exception | None = None
    signature: dict[str, Any] | None = None
    for _ in range(6):
        try:
            signature = request_json(
                "GET",
                f"{base_url.rstrip('/')}/tee/signature/{request_id}?{query}",
                tor_proxy,
                api_key,
            )
            break
        except RuntimeError as exc:
            last_error = exc
            time.sleep(0.5)
    if signature is None:
        raise RuntimeError(f"could not fetch the TEE response signature: {last_error}")
    if not signature.get("text") or not signature.get("signature"):
        raise RuntimeError("TEE signature response is missing text or signature")
    returned_address = str(signature.get("signing_address") or signing_address)
    if returned_address.lower() != signing_address.lower():
        raise RuntimeError(
            "response signature address does not match the attested signing address"
        )
    print("signature: payload fetched and signing address matches attestation")
    print(
        "cryptographic signature recovery: not performed (requires optional eth-account package)"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.environ.get("NANOGPT_BASE_URL", "https://nano-gpt.com/api/v1"),
    )
    parser.add_argument(
        "--tor-proxy",
        default=os.environ.get("KIMI_K3_TOR_PROXY"),
        help="verified loopback socks5h:// Tor listener",
    )
    parser.add_argument("--model", default="TEE/kimi-k3")
    parser.add_argument("--attest", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    api_key = os.environ.get("NANOGPT_API_KEY")
    if not args.tor_proxy:
        print("check failed: --tor-proxy is required", file=sys.stderr)
        return 2
    try:
        check_catalog(args.base_url, args.model, api_key, args.tor_proxy)
        report: dict[str, Any] | None = None
        if args.attest or args.smoke:
            if not api_key:
                raise RuntimeError(
                    "NANOGPT_API_KEY is required for attestation or smoke testing"
                )
            report = check_attestation(
                args.base_url, args.model, api_key, args.tor_proxy
            )
        if args.smoke:
            result = smoke_completion(
                args.base_url, args.model, api_key or "", args.tor_proxy
            )
            check_signature(
                args.base_url,
                args.model,
                api_key or "",
                str(result["id"]),
                str((report or {})["signing_address"]),
                args.tor_proxy,
            )
    except RuntimeError as exc:
        print(f"check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
