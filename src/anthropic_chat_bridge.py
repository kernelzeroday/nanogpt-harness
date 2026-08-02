#!/usr/bin/env python3
"""Bridge Claude Code's Anthropic Messages API to NanoGPT Chat Completions.

NanoGPT's GPU-TEE models stream through /chat/completions, but not through the
Anthropic-compatible /messages endpoint.  This local-only bridge translates the
request and SSE response formats while pinning the upstream model.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tor_http import TorResponse, open_url

Json = dict[str, Any]
Emit = Callable[[str, Json], None]


class BridgeError(ValueError):
    """An Anthropic request could not be translated safely."""


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _text_from_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return _json_compact(content)

    texts: list[str] = []
    for block in content:
        if isinstance(block, str):
            texts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            texts.append(str(block.get("text", "")))
        elif isinstance(block, dict):
            texts.append(_json_compact(block))
    return "\n".join(text for text in texts if text)


def _openai_content(parts: list[Json]) -> Any:
    if not parts:
        return ""
    if all(part.get("type") == "text" for part in parts):
        return "\n".join(str(part.get("text", "")) for part in parts)
    return parts


def _anthropic_part_to_openai(block: Any) -> Json | None:
    if isinstance(block, str):
        return {"type": "text", "text": block}
    if not isinstance(block, dict):
        return {"type": "text", "text": _json_compact(block)}

    block_type = block.get("type")
    if block_type == "text":
        return {"type": "text", "text": str(block.get("text", ""))}
    if block_type == "image":
        source = block.get("source") or {}
        if source.get("type") == "base64":
            media_type = source.get("media_type", "image/png")
            data = source.get("data", "")
            return {
                "type": "image_url",
                "image_url": {"url": f"data:{media_type};base64,{data}"},
            }
        if source.get("type") == "url":
            return {
                "type": "image_url",
                "image_url": {"url": str(source.get("url", ""))},
            }
        raise BridgeError(f"unsupported Anthropic image source: {source.get('type')!r}")
    if block_type in {"thinking", "redacted_thinking"}:
        # Reasoning blocks are not portable conversation input. The useful
        # assistant text and tool calls are preserved separately.
        return None
    return {"type": "text", "text": _json_compact(block)}


def _convert_user_message(content: Any) -> list[Json]:
    blocks = (
        content
        if isinstance(content, list)
        else [{"type": "text", "text": str(content)}]
    )
    converted: list[Json] = []
    ordinary_parts: list[Json] = []

    def flush_ordinary() -> None:
        if ordinary_parts:
            converted.append(
                {"role": "user", "content": _openai_content(ordinary_parts.copy())}
            )
            ordinary_parts.clear()

    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            flush_ordinary()
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": str(block.get("tool_use_id", "")),
                    "content": _text_from_blocks(block.get("content", "")),
                }
            )
            continue
        part = _anthropic_part_to_openai(block)
        if part is not None:
            ordinary_parts.append(part)

    flush_ordinary()
    return converted or [{"role": "user", "content": ""}]


def _convert_assistant_message(content: Any) -> Json:
    blocks = (
        content
        if isinstance(content, list)
        else [{"type": "text", "text": str(content)}]
    )
    text_parts: list[str] = []
    tool_calls: list[Json] = []

    for block in blocks:
        if not isinstance(block, dict):
            text_parts.append(str(block))
            continue
        block_type = block.get("type")
        if block_type == "text":
            text_parts.append(str(block.get("text", "")))
        elif block_type == "tool_use":
            tool_input: Any = block.get("input", {})
            tool_calls.append(
                {
                    "id": str(block.get("id") or f"toolu_{uuid.uuid4().hex}"),
                    "type": "function",
                    "function": {
                        "name": str(block.get("name", "")),
                        "arguments": _json_compact(tool_input),
                    },
                }
            )

    message: Json = {"role": "assistant", "content": "\n".join(text_parts) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return message


def _convert_tool_choice(choice: Any) -> Any:
    if choice is None or isinstance(choice, str):
        return choice
    if not isinstance(choice, dict):
        return "auto"
    choice_type = choice.get("type")
    if choice_type in {"auto", "none"}:
        return choice_type
    if choice_type == "any":
        return "required"
    if choice_type == "tool":
        return {
            "type": "function",
            "function": {"name": str(choice.get("name", ""))},
        }
    return "auto"


def anthropic_to_chat(body: Json, model: str, reasoning_effort: str) -> Json:
    """Translate an Anthropic Messages request to OpenAI Chat Completions."""
    messages: list[Json] = []
    system_parts: list[str] = []
    system_text = _text_from_blocks(body.get("system", ""))
    if system_text:
        system_parts.append(system_text)

    for message in body.get("messages", []):
        if not isinstance(message, dict):
            raise BridgeError("each message must be an object")
        role = message.get("role")
        if role == "system":
            message_text = _text_from_blocks(message.get("content", ""))
            if message_text:
                system_parts.append(message_text)
        elif role == "user":
            messages.extend(_convert_user_message(message.get("content", "")))
        elif role == "assistant":
            messages.append(_convert_assistant_message(message.get("content", "")))
        else:
            raise BridgeError(f"unsupported Anthropic role: {role!r}")

    # Some Claude Code/provider combinations normalize the top-level Anthropic
    # system prompt into one or more messages with role=system. Chat Completions
    # providers are most compatible when all system text is merged at the front.
    if system_parts:
        messages.insert(0, {"role": "system", "content": "\n\n".join(system_parts)})

    payload: Json = {
        # Intentionally ignore body["model"]: this bridge is a TEE model pin.
        "model": model,
        "messages": messages,
        "max_tokens": int(body.get("max_tokens", 32768)),
        "stream": bool(body.get("stream", False)),
        "reasoning_effort": reasoning_effort,
        "parallel_tool_calls": False,
    }

    if payload["stream"]:
        payload["stream_options"] = {"include_usage": True}

    if body.get("stop_sequences"):
        payload["stop"] = body["stop_sequences"]

    tools: list[Json] = []
    for tool in body.get("tools", []):
        if not isinstance(tool, dict):
            continue
        tool_type = tool.get("type")
        if isinstance(tool_type, str) and tool_type.startswith("web_search_"):
            raise BridgeError(
                "Anthropic server-side WebSearch is unavailable through the "
                f"NanoGPT bridge (tool type {tool_type!r}); use a client-side "
                "Tor-routed search tool instead"
            )
        if not tool.get("name"):
            continue
        function: Json = {
            "name": str(tool["name"]),
            "parameters": tool.get("input_schema")
            or {"type": "object", "properties": {}},
        }
        if tool.get("description"):
            function["description"] = str(tool["description"])
        tools.append({"type": "function", "function": function})
    if tools:
        payload["tools"] = tools
        choice = _convert_tool_choice(body.get("tool_choice"))
        if choice is not None:
            payload["tool_choice"] = choice

    return payload


def _parse_tool_input(arguments: Any) -> Json:
    if isinstance(arguments, dict):
        return arguments
    try:
        parsed = json.loads(arguments or "{}")
    except (TypeError, json.JSONDecodeError):
        return {"_raw": str(arguments or "")}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def chat_to_anthropic(data: Json, model: str) -> Json:
    """Translate a non-streaming Chat Completions response."""
    choices = data.get("choices") or []
    if not choices:
        raise BridgeError("NanoGPT returned no choices")
    choice = choices[0]
    message = choice.get("message") or {}
    content: list[Json] = []

    text = message.get("content")
    if isinstance(text, list):
        text = "".join(
            str(part.get("text", ""))
            for part in text
            if isinstance(part, dict) and part.get("type") in {"text", "output_text"}
        )
    if text:
        content.append({"type": "text", "text": str(text)})

    for tool_call in message.get("tool_calls") or []:
        function = tool_call.get("function") or {}
        content.append(
            {
                "type": "tool_use",
                "id": str(tool_call.get("id") or f"toolu_{uuid.uuid4().hex}"),
                "name": str(function.get("name", "")),
                "input": _parse_tool_input(function.get("arguments")),
            }
        )

    finish_reason = choice.get("finish_reason")
    stop_reason = {
        "tool_calls": "tool_use",
        "length": "max_tokens",
        "content_filter": "refusal",
    }.get(finish_reason, "end_turn")
    usage = data.get("usage") or {}
    return {
        "id": str(data.get("id") or f"msg_{uuid.uuid4().hex}"),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


class StreamTranslator:
    """Translate OpenAI chat-completion chunks into Anthropic SSE events."""

    def __init__(
        self,
        model: str,
        emit: Emit,
        request_id_callback: Callable[[str], None] | None = None,
    ):
        self.model = model
        self.emit = emit
        self.request_id_callback = request_id_callback
        self.message_id = f"msg_{uuid.uuid4().hex}"
        self.next_block_index = 0
        self.text_index: int | None = None
        self.tool_states: dict[int, Json] = {}
        self.finish_reason: str | None = None
        self.input_tokens = 0
        self.output_tokens = 0
        self.started = False

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        self.emit(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": self.message_id,
                    "type": "message",
                    "role": "assistant",
                    "model": self.model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        )

    def _close_text(self) -> None:
        if self.text_index is not None:
            self.emit(
                "content_block_stop",
                {"type": "content_block_stop", "index": self.text_index},
            )
            self.text_index = None

    def _emit_text(self, text: str) -> None:
        if not text:
            return
        if self.text_index is None:
            self.text_index = self.next_block_index
            self.next_block_index += 1
            self.emit(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": self.text_index,
                    "content_block": {"type": "text", "text": ""},
                },
            )
        self.emit(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": self.text_index,
                "delta": {"type": "text_delta", "text": text},
            },
        )

    def _tool_state(self, upstream_index: int) -> Json:
        state = self.tool_states.get(upstream_index)
        if state is None:
            state = {
                "anthropic_index": self.next_block_index,
                "id": "",
                "name": "",
                "pending_arguments": "",
                "started": False,
                "stopped": False,
            }
            self.next_block_index += 1
            self.tool_states[upstream_index] = state
        return state

    def _start_tool(self, state: Json) -> None:
        if state["started"]:
            return
        state["started"] = True
        state["id"] = state["id"] or f"toolu_{uuid.uuid4().hex}"
        state["name"] = state["name"] or "unknown_tool"
        self.emit(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": state["anthropic_index"],
                "content_block": {
                    "type": "tool_use",
                    "id": state["id"],
                    "name": state["name"],
                    "input": {},
                },
            },
        )
        if state["pending_arguments"]:
            self.emit(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": state["anthropic_index"],
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": state["pending_arguments"],
                    },
                },
            )
            state["pending_arguments"] = ""

    def _emit_tool_delta(self, tool_delta: Json) -> None:
        self._close_text()
        upstream_index = int(tool_delta.get("index") or 0)
        state = self._tool_state(upstream_index)
        if tool_delta.get("id"):
            state["id"] += str(tool_delta["id"])
        function = tool_delta.get("function") or {}
        if function.get("name"):
            state["name"] += str(function["name"])
        arguments = str(function.get("arguments") or "")

        if not state["started"]:
            state["pending_arguments"] += arguments
            if state["id"] or state["name"]:
                self._start_tool(state)
            return
        if arguments:
            self.emit(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": state["anthropic_index"],
                    "delta": {"type": "input_json_delta", "partial_json": arguments},
                },
            )

    def feed(self, chunk: Json) -> None:
        self.start()
        request_id = chunk.get("id")
        if request_id and self.request_id_callback:
            self.request_id_callback(str(request_id))
            self.request_id_callback = None

        usage = chunk.get("usage") or {}
        if usage:
            self.input_tokens = int(usage.get("prompt_tokens") or self.input_tokens)
            self.output_tokens = int(
                usage.get("completion_tokens") or self.output_tokens
            )

        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, list):
                content = "".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict)
                    and part.get("type") in {"text", "output_text"}
                )
            if content:
                self._emit_text(str(content))
            for tool_delta in delta.get("tool_calls") or []:
                self._emit_tool_delta(tool_delta)
            if choice.get("finish_reason") is not None:
                self.finish_reason = str(choice["finish_reason"])

    def finish(self) -> None:
        self.start()
        self._close_text()
        for _, state in sorted(self.tool_states.items()):
            self._start_tool(state)
            if not state["stopped"]:
                self.emit(
                    "content_block_stop",
                    {"type": "content_block_stop", "index": state["anthropic_index"]},
                )
                state["stopped"] = True

        stop_reason = {
            "tool_calls": "tool_use",
            "length": "max_tokens",
            "content_filter": "refusal",
        }.get(self.finish_reason or "", "end_turn")
        self.emit(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": self.output_tokens},
            },
        )
        self.emit("message_stop", {"type": "message_stop"})


@dataclass(frozen=True)
class BridgeConfig:
    api_key: str
    base_url: str
    tor_proxy: str
    model: str = "TEE/kimi-k3"
    reasoning_effort: str = "high"
    timeout_seconds: int = 800
    request_id_file: Path | None = None


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], config: BridgeConfig):
        self.config = config
        super().__init__(address, BridgeHandler)


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "kimi-k3-bridge"
    sys_version = ""

    @property
    def bridge(self) -> BridgeServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Never log request bodies, prompts, or authorization headers.
        sys.stderr.write(f"bridge: {self.address_string()} {fmt % args}\n")

    def _json_response(self, status: int, body: Json) -> None:
        encoded = _json_compact(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json(self) -> Json:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise BridgeError("invalid Content-Length") from exc
        if length <= 0 or length > 50 * 1024 * 1024:
            raise BridgeError("request body is empty or too large")
        try:
            value = json.loads(self.rfile.read(length))
        except json.JSONDecodeError as exc:
            raise BridgeError("invalid JSON request") from exc
        if not isinstance(value, dict):
            raise BridgeError("request body must be a JSON object")
        return value

    def do_GET(self) -> None:
        path = urlparse(self.path).path.rstrip("/")
        if path in {"", "/health", "/v1/health"}:
            self._json_response(
                200,
                {
                    "status": "ok",
                    "model": self.bridge.config.model,
                    "upstream": self.bridge.config.base_url,
                },
            )
            return
        self._json_response(
            404,
            {"type": "error", "error": {"type": "not_found", "message": "not found"}},
        )

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path.rstrip("/")
        if path in {"", "/v1", "/health", "/v1/health"}:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/")
        try:
            body = self._read_json()
            if path in {"/v1/messages/count_tokens", "/messages/count_tokens"}:
                serialized = _json_compact(
                    {
                        "system": body.get("system"),
                        "messages": body.get("messages"),
                        "tools": body.get("tools"),
                    }
                )
                self._json_response(
                    200, {"input_tokens": max(1, (len(serialized) + 3) // 4)}
                )
                return
            if path not in {"/v1/messages", "/messages"}:
                self._json_response(
                    404,
                    {
                        "type": "error",
                        "error": {"type": "not_found", "message": "not found"},
                    },
                )
                return
            payload = anthropic_to_chat(
                body,
                self.bridge.config.model,
                self.bridge.config.reasoning_effort,
            )
            self._call_upstream(payload)
        except BridgeError as exc:
            self._json_response(
                400,
                {
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": str(exc)},
                },
            )
        except (BrokenPipeError, ConnectionResetError):
            return

    def _upstream_request(self, payload: Json) -> TorResponse:
        endpoint = self.bridge.config.base_url.rstrip("/") + "/chat/completions"
        return open_url(
            "POST",
            endpoint,
            self.bridge.config.tor_proxy,
            body=_json_compact(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.bridge.config.api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream"
                if payload["stream"]
                else "application/json",
            },
            timeout=self.bridge.config.timeout_seconds,
        )

    def _save_request_id(self, request_id: str) -> None:
        destination = self.bridge.config.request_id_file
        if destination is None:
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        temporary.write_text(request_id + "\n", encoding="utf-8")
        temporary.replace(destination)

    def _call_upstream(self, payload: Json) -> None:
        try:
            response = self._upstream_request(payload)
        except (OSError, http.client.HTTPException) as exc:
            self._json_response(
                502,
                {
                    "type": "error",
                    "error": {
                        "type": "api_connection_error",
                        "message": str(exc),
                    },
                },
            )
            return

        with response:
            if response.status >= 400:
                raw = response.read()
                try:
                    error = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    error = {
                        "error": {"message": raw.decode("utf-8", "replace")[:1000]}
                    }
                message = error.get("error", error)
                if not isinstance(message, dict):
                    message = {"message": str(message)}
                self._json_response(
                    response.status,
                    {
                        "type": "error",
                        "error": {
                            "type": str(
                                message.get("type")
                                or message.get("code")
                                or "api_error"
                            ),
                            "message": str(
                                message.get("message") or "NanoGPT request failed"
                            ),
                        },
                    },
                )
                return
            if payload["stream"]:
                self._stream_response(response)
                return
            raw = response.read()
            try:
                upstream = json.loads(raw)
                request_id = upstream.get("id")
                if request_id:
                    self._save_request_id(str(request_id))
                converted = chat_to_anthropic(upstream, self.bridge.config.model)
            except (json.JSONDecodeError, UnicodeDecodeError, BridgeError) as exc:
                self._json_response(
                    502,
                    {
                        "type": "error",
                        "error": {
                            "type": "api_error",
                            "message": f"invalid NanoGPT response: {exc}",
                        },
                    },
                )
                return
            self._json_response(200, converted)

    def _emit_sse(self, event: str, data: Json) -> None:
        encoded = f"event: {event}\ndata: {_json_compact(data)}\n\n".encode()
        self.wfile.write(encoded)
        self.wfile.flush()

    def _stream_response(self, response: Any) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        translator = StreamTranslator(
            self.bridge.config.model,
            self._emit_sse,
            self._save_request_id,
        )
        translator.start()
        for raw_line in response:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line or line.startswith(":") or not line.startswith("data:"):
                continue
            data_text = line[5:].strip()
            if data_text == "[DONE]":
                break
            try:
                chunk = json.loads(data_text)
            except json.JSONDecodeError:
                continue
            if isinstance(chunk, dict) and chunk.get("error"):
                error = chunk["error"]
                message = (
                    error.get("message") if isinstance(error, dict) else str(error)
                )
                self._emit_sse(
                    "error",
                    {
                        "type": "error",
                        "error": {"type": "api_error", "message": str(message)},
                    },
                )
                return
            if isinstance(chunk, dict):
                translator.feed(chunk)
        translator.finish()
        self.close_connection = True


def create_server(host: str, port: int, config: BridgeConfig) -> BridgeServer:
    return BridgeServer((host, port), config)


def _parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--port-file", type=Path)
    parser.add_argument("--request-id-file", type=Path)
    parser.add_argument(
        "--api-key-stdin",
        action="store_true",
        help="read the NanoGPT API key from one stdin line instead of the environment",
    )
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
    parser.add_argument(
        "--reasoning-effort",
        choices=("none", "minimal", "low", "medium", "high", "xhigh"),
        default=os.environ.get("KIMI_K3_REASONING_EFFORT", "high"),
    )
    parser.add_argument("--timeout-seconds", type=int, default=800)
    return parser.parse_args(argv)


def main(argv: Iterable[str] | None = None) -> int:
    args = _parse_args(argv)
    api_key = os.environ.pop("NANOGPT_API_KEY", "")
    if args.api_key_stdin:
        api_key = sys.stdin.readline().rstrip("\r\n")
    if not api_key:
        print("error: NANOGPT_API_KEY is required", file=sys.stderr)
        return 2
    if not args.tor_proxy:
        print("error: --tor-proxy is required", file=sys.stderr)
        return 2

    config = BridgeConfig(
        api_key=api_key,
        base_url=args.base_url,
        tor_proxy=args.tor_proxy,
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        timeout_seconds=args.timeout_seconds,
        request_id_file=args.request_id_file,
    )
    server = create_server(args.host, args.port, config)
    if args.port_file:
        args.port_file.parent.mkdir(parents=True, exist_ok=True)
        args.port_file.write_text(str(server.server_port) + "\n", encoding="utf-8")

    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
