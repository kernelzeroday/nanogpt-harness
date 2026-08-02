from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

ROOT = Path(__file__).resolve().parents[1]


class FakeNanoGPTHandler(BaseHTTPRequestHandler):
    request_bodies: ClassVar[list[dict[str, Any]]] = []

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        request_body = json.loads(self.rfile.read(length))
        type(self).request_bodies.append(request_body)
        if len(type(self).request_bodies) == 1:
            arguments = json.dumps({"file_path": str(ROOT / "README.md"), "limit": 1})
            chunks = [
                {
                    "id": "chatcmpl_fake_tool",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant"},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "chatcmpl_fake_tool",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_fake_read",
                                        "type": "function",
                                        "function": {
                                            "name": "Read",
                                            "arguments": arguments,
                                        },
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "chatcmpl_fake_tool",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
                },
            ]
        else:
            chunks = [
                {
                    "id": "chatcmpl_fake_final",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant"},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "chatcmpl_fake_final",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "bridge-tool-loop-ok"},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "chatcmpl_fake_final",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 2},
                },
            ]
        payload = (
            "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            + "data: [DONE]\n\n"
        )
        encoded = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


@unittest.skipUnless(shutil.which("claude"), "Claude Code is not installed")
class LauncherE2ETests(unittest.TestCase):
    def test_real_claude_cli_accepts_bridge_stream(self) -> None:
        FakeNanoGPTHandler.request_bodies = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeNanoGPTHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as state_dir:
                fake_bin = Path(state_dir) / "bin"
                fake_bin.mkdir()
                fake_sandbox = fake_bin / "sandbox-exec"
                fake_sandbox.write_text(
                    """#!/bin/sh
set -eu
[ "$1" = "-f" ]
shift 2
case "$*" in
    *src/tor_guard.py*) printf '%s\\n' 'socks5h://127.0.0.1:1'; exit 0 ;;
esac
exec "$@"
""",
                    encoding="utf-8",
                )
                fake_sandbox.chmod(0o755)
                env = os.environ.copy()
                env.update(
                    {
                        "NANOGPT_API_KEY": "fake-test-key",
                        "NANOGPT_BASE_URL": f"http://127.0.0.1:{server.server_port}/api/v1",
                        "KIMI_K3_STATE_DIR": state_dir,
                        "PATH": f"{fake_bin}:{env['PATH']}",
                        "NO_PROXY": "127.0.0.1,localhost",
                        "no_proxy": "127.0.0.1,localhost",
                    }
                )
                result = subprocess.run(
                    [str(ROOT / "kimik3"), "--bare", "-p", "Return the test marker."],
                    cwd=ROOT,
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=45,
                    check=False,
                )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("bridge-tool-loop-ok", result.stdout)
            self.assertEqual(len(FakeNanoGPTHandler.request_bodies), 2)
            first_request, second_request = FakeNanoGPTHandler.request_bodies
            self.assertEqual(first_request["model"], "TEE/kimi-k3")
            self.assertTrue(first_request["stream"])
            self.assertIn(
                "Read", [tool["function"]["name"] for tool in first_request["tools"]]
            )
            tool_results = [
                message
                for message in second_request["messages"]
                if message["role"] == "tool"
            ]
            self.assertEqual(tool_results[0]["tool_call_id"], "call_fake_read")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
