from __future__ import annotations

import json
import platform
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tor_http import TorProxy, TorTransportError, open_url


def recv_exact(sock: socket.socket, size: int) -> bytes:
    result = bytearray()
    while len(result) < size:
        chunk = sock.recv(size - len(result))
        if not chunk:
            raise RuntimeError("client closed the fake SOCKS connection")
        result.extend(chunk)
    return bytes(result)


class FakeSocksHandler(socketserver.BaseRequestHandler):
    destinations: ClassVar[list[tuple[str, int]]] = []
    requests: ClassVar[list[bytes]] = []

    def handle(self) -> None:
        sock = self.request
        assert isinstance(sock, socket.socket)
        if recv_exact(sock, 3) != b"\x05\x01\x00":
            return
        sock.sendall(b"\x05\x00")
        version, command, reserved, address_type = recv_exact(sock, 4)
        if (version, command, reserved, address_type) != (5, 1, 0, 3):
            return
        length = recv_exact(sock, 1)[0]
        hostname = recv_exact(sock, length).decode("ascii")
        port = int.from_bytes(recv_exact(sock, 2), "big")
        type(self).destinations.append((hostname, port))
        sock.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")

        request = bytearray()
        while b"\r\n\r\n" not in request:
            request.extend(sock.recv(4096))
        type(self).requests.append(bytes(request))
        body = json.dumps({"route": "socks5h"}).encode()
        sock.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )


class TorTransportTests(unittest.TestCase):
    def test_hostname_and_dns_resolution_are_sent_to_socks_proxy(self) -> None:
        FakeSocksHandler.destinations = []
        FakeSocksHandler.requests = []
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), FakeSocksHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            proxy = f"socks5h://127.0.0.1:{server.server_address[1]}"
            with open_url(
                "GET", "http://not-in-local-dns.invalid/private?q=1", proxy
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read()), {"route": "socks5h"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(
            FakeSocksHandler.destinations, [("not-in-local-dns.invalid", 80)]
        )
        self.assertIn(b"GET /private?q=1 HTTP/1.1", FakeSocksHandler.requests[0])

    def test_proxy_must_be_loopback_socks5h(self) -> None:
        invalid = (
            "socks5://127.0.0.1:9150",
            "http://127.0.0.1:9150",
            "socks5h://198.51.100.10:9150",
            "socks5h://user:pass@127.0.0.1:9150",
            "socks5h://127.0.0.1:9150/unexpected",
        )
        for proxy in invalid:
            with self.subTest(proxy=proxy), self.assertRaises(TorTransportError):
                TorProxy.parse(proxy)


@unittest.skipUnless(
    platform.system() == "Darwin" and shutil.which("sandbox-exec"),
    "the fail-closed profile is a macOS sandbox",
)
class NetworkSandboxTests(unittest.TestCase):
    def test_direct_external_socket_is_denied(self) -> None:
        code = (
            "import errno,socket,sys; "
            "\ntry: socket.create_connection(('1.1.1.1',443),1)"
            "\nexcept OSError as exc: sys.exit(0 if exc.errno in (errno.EPERM,errno.EACCES) else 3)"
            "\nelse: sys.exit(4)"
        )
        result = subprocess.run(
            [
                "sandbox-exec",
                "-f",
                str(ROOT / "config" / "tor-only.sb"),
                sys.executable,
                "-c",
                code,
            ],
            check=False,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)


class LauncherPrivacyTests(unittest.TestCase):
    def test_telemetry_controls_and_sandbox_wraps_are_present(self) -> None:
        launcher = (ROOT / "kimik3").read_text(encoding="utf-8")
        required = (
            "export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
            "export DISABLE_TELEMETRY=1",
            "export DO_NOT_TRACK=1",
            "export DISABLE_ERROR_REPORTING=1",
            "export DISABLE_AUTOUPDATER=1",
            "export OTEL_METRICS_EXPORTER=none",
            "export OTEL_LOGS_EXPORTER=none",
            "export OTEL_TRACES_EXPORTER=none",
            "unset CLAUDE_CODE_ENHANCED_TELEMETRY_BETA",
            "export ENABLE_CLAUDEAI_MCP_SERVERS=false",
            'sandbox-exec -f "$SANDBOX_PROFILE" claude',
            'python3 "$SCRIPT_DIR/src/anthropic_chat_bridge.py"',
        )
        for setting in required:
            with self.subTest(setting=setting):
                self.assertIn(setting, launcher)


if __name__ == "__main__":
    unittest.main()
