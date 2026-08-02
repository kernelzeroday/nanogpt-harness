"""Minimal HTTP(S)-over-SOCKS5 transport with proxy-side DNS resolution."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from dataclasses import dataclass
from types import TracebackType
from typing import Any
from urllib.parse import SplitResult, urlsplit


class TorTransportError(OSError):
    """A request could not be completed through the configured SOCKS proxy."""


@dataclass(frozen=True)
class TorProxy:
    host: str
    port: int

    @classmethod
    def parse(cls, value: str) -> TorProxy:
        parsed = urlsplit(value)
        if parsed.scheme.lower() != "socks5h":
            raise TorTransportError("Tor proxy URL must use socks5h:// for remote DNS")
        if (
            parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise TorTransportError("Tor proxy URL must contain only a host and port")
        if not parsed.hostname or not parsed.port:
            raise TorTransportError("Tor proxy URL must include a host and port")
        if not _is_loopback_host(parsed.hostname):
            raise TorTransportError("Tor proxy must be a loopback listener")
        return cls(parsed.hostname, parsed.port)

    def as_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"socks5h://{host}:{self.port}"


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_loopback_url(url: str) -> bool:
    parsed = urlsplit(url)
    return bool(parsed.hostname and _is_loopback_host(parsed.hostname))


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise TorTransportError("SOCKS proxy closed the connection early")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _socks5_connect(
    proxy: TorProxy, host: str, port: int, timeout: float
) -> socket.socket:
    try:
        sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
        sock.settimeout(timeout)
        sock.sendall(b"\x05\x01\x00")
        if _recv_exact(sock, 2) != b"\x05\x00":
            raise TorTransportError("Tor SOCKS proxy rejected unauthenticated SOCKS5")

        encoded_host = host.encode("idna")
        if not encoded_host or len(encoded_host) > 255:
            raise TorTransportError("target hostname is invalid for SOCKS5 remote DNS")
        request = (
            b"\x05\x01\x00\x03"
            + bytes([len(encoded_host)])
            + encoded_host
            + port.to_bytes(2, "big")
        )
        sock.sendall(request)

        version, reply, _, address_type = _recv_exact(sock, 4)
        if version != 5 or reply != 0:
            raise TorTransportError(f"Tor SOCKS connect failed with reply code {reply}")
        if address_type == 1:
            _recv_exact(sock, 4)
        elif address_type == 3:
            _recv_exact(sock, _recv_exact(sock, 1)[0])
        elif address_type == 4:
            _recv_exact(sock, 16)
        else:
            raise TorTransportError("Tor SOCKS proxy returned an unknown address type")
        _recv_exact(sock, 2)
        return sock
    except Exception:
        if "sock" in locals():
            sock.close()
        raise


class _SocksHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, proxy: TorProxy, timeout: float):
        self._tor_proxy = proxy
        super().__init__(host, port, timeout=timeout)

    def connect(self) -> None:
        self.sock = _socks5_connect(
            self._tor_proxy, self.host, self.port, float(self.timeout or 60)
        )


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, proxy: TorProxy, timeout: float):
        self._tor_proxy = proxy
        self._tor_tls_context = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=self._tor_tls_context)

    def connect(self) -> None:
        raw_socket = _socks5_connect(
            self._tor_proxy, self.host, self.port, float(self.timeout or 60)
        )
        self.sock = self._tor_tls_context.wrap_socket(
            raw_socket, server_hostname=self.host
        )


class TorResponse:
    """Own both the HTTP response and its connection for reliable cleanup."""

    def __init__(
        self, connection: http.client.HTTPConnection, response: http.client.HTTPResponse
    ):
        self._connection = connection
        self._response = response

    @property
    def status(self) -> int:
        return self._response.status

    @property
    def reason(self) -> str:
        return str(self._response.reason)

    def read(self, amount: int | None = None) -> bytes:
        return self._response.read(amount)

    def __iter__(self) -> Any:
        return iter(self._response)

    def close(self) -> None:
        self._response.close()
        self._connection.close()

    def __enter__(self) -> TorResponse:  # noqa: PYI034 - Python 3.10, no typing.Self
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def _request_target(parsed: SplitResult) -> str:
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    return target


def open_url(
    method: str,
    url: str,
    proxy_url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 60,
) -> TorResponse:
    """Open a URL through SOCKS5h, except for an explicit loopback target."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise TorTransportError("target URL must be an absolute HTTP(S) URL")
    if parsed.username or parsed.password:
        raise TorTransportError("credentials in target URLs are not supported")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    request_headers = dict(headers or {})
    request_headers.setdefault("Accept-Encoding", "identity")

    if is_loopback_url(url):
        connection_type = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        connection: http.client.HTTPConnection = connection_type(
            parsed.hostname, port, timeout=timeout
        )
    else:
        proxy = TorProxy.parse(proxy_url)
        socks_type = (
            _SocksHTTPSConnection if parsed.scheme == "https" else _SocksHTTPConnection
        )
        connection = socks_type(parsed.hostname, port, proxy, timeout)

    try:
        connection.request(
            method, _request_target(parsed), body=body, headers=request_headers
        )
        return TorResponse(connection, connection.getresponse())
    except Exception:
        connection.close()
        raise
