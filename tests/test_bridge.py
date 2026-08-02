from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from anthropic_chat_bridge import (
    BridgeError,
    StreamTranslator,
    anthropic_to_chat,
    chat_to_anthropic,
)


class RequestConversionTests(unittest.TestCase):
    def test_model_is_pinned_and_tools_round_trip(self) -> None:
        request = {
            "model": "claude-sonnet-4-5",
            "max_tokens": 2048,
            "stream": True,
            "system": [{"type": "text", "text": "Be useful."}],
            "messages": [
                {"role": "user", "content": "Read the file"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "read_file",
                            "input": {"path": "README.md"},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_1",
                            "content": "hello",
                        }
                    ],
                },
            ],
            "tools": [
                {
                    "name": "read_file",
                    "description": "Read a file",
                    "input_schema": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                }
            ],
            "tool_choice": {"type": "auto"},
        }
        converted = anthropic_to_chat(request, "TEE/kimi-k3", "high")
        self.assertEqual(converted["model"], "TEE/kimi-k3")
        self.assertTrue(converted["stream"])
        self.assertEqual(converted["reasoning_effort"], "high")
        self.assertFalse(converted["parallel_tool_calls"])
        self.assertEqual(
            converted["messages"][0], {"role": "system", "content": "Be useful."}
        )
        self.assertEqual(
            converted["messages"][2]["tool_calls"][0]["function"]["name"], "read_file"
        )
        self.assertEqual(converted["messages"][3]["role"], "tool")
        self.assertEqual(
            converted["tools"][0]["function"]["parameters"]["required"], ["path"]
        )

    def test_image_conversion(self) -> None:
        converted = anthropic_to_chat(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "describe"},
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": "AAAA",
                                },
                            },
                        ],
                    }
                ]
            },
            "TEE/kimi-k3",
            "medium",
        )
        content = converted["messages"][0]["content"]
        self.assertEqual(content[1]["image_url"]["url"], "data:image/png;base64,AAAA")

    def test_server_side_web_search_is_rejected_explicitly(self) -> None:
        with self.assertRaisesRegex(
            BridgeError,
            "Anthropic server-side WebSearch is unavailable.*client-side "
            "Tor-routed search tool",
        ):
            anthropic_to_chat(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Perform a web search for the query: example",
                        }
                    ],
                    "tools": [
                        {
                            "type": "web_search_20250305",
                            "max_uses": 8,
                        }
                    ],
                    "tool_choice": {"type": "tool", "name": "web_search"},
                },
                "TEE/kimi-k3",
                "high",
            )

    def test_system_role_messages_are_merged_at_front(self) -> None:
        converted = anthropic_to_chat(
            {
                "system": [{"type": "text", "text": "Top-level policy."}],
                "messages": [
                    {"role": "user", "content": "first user turn"},
                    {
                        "role": "system",
                        "content": [
                            {"type": "text", "text": "Provider-injected policy."}
                        ],
                    },
                    {"role": "assistant", "content": "acknowledged"},
                ],
            },
            "TEE/kimi-k3",
            "high",
        )
        self.assertEqual(converted["messages"][0]["role"], "system")
        self.assertEqual(
            converted["messages"][0]["content"],
            "Top-level policy.\n\nProvider-injected policy.",
        )
        self.assertEqual(
            [message["role"] for message in converted["messages"]],
            ["system", "user", "assistant"],
        )


class ResponseConversionTests(unittest.TestCase):
    def test_non_streaming_tool_call(self) -> None:
        converted = chat_to_anthropic(
            {
                "id": "chatcmpl_1",
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "function": {
                                        "name": "shell",
                                        "arguments": '{"cmd":"pwd"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            },
            "TEE/kimi-k3",
        )
        self.assertEqual(converted["stop_reason"], "tool_use")
        self.assertEqual(converted["content"][0]["input"], {"cmd": "pwd"})
        self.assertEqual(converted["usage"], {"input_tokens": 12, "output_tokens": 4})

    def test_streaming_text_and_tool_events(self) -> None:
        events: list[tuple[str, dict[str, Any]]] = []
        translator = StreamTranslator(
            "TEE/kimi-k3", lambda event, data: events.append((event, data))
        )
        translator.feed(
            {
                "id": "chatcmpl_1",
                "choices": [{"delta": {"content": "Checking "}, "finish_reason": None}],
            }
        )
        translator.feed(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": "shell",
                                        "arguments": '{"cmd":',
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            }
        )
        translator.feed(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": '"pwd"}'}}
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 7},
            }
        )
        translator.finish()

        names = [name for name, _ in events]
        self.assertEqual(names[0], "message_start")
        self.assertIn("content_block_delta", names)
        self.assertEqual(names[-2:], ["message_delta", "message_stop"])
        tool_start = next(
            data
            for name, data in events
            if name == "content_block_start"
            and data["content_block"]["type"] == "tool_use"
        )
        self.assertEqual(tool_start["content_block"]["name"], "shell")
        partials = [
            data["delta"]["partial_json"]
            for name, data in events
            if name == "content_block_delta"
            and data["delta"]["type"] == "input_json_delta"
        ]
        self.assertEqual("".join(partials), '{"cmd":"pwd"}')


if __name__ == "__main__":
    unittest.main()
