import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nemollm.anthropic_client import AnthropicClient
from nemollm.gemini_client import GeminiClient
from nemollm.openai_client import OpenAIClient
from nemollm.openai_responses_client import OpenAIResponsesClient
from nemollm.registry import ModelRegistry
from nemollm.types import ChatMessage, ToolDefinition


def _sse_mock_response(events: list[dict | str], status_code: int = 200) -> MagicMock:
    lines: list[bytes] = []
    for ev in events:
        if isinstance(ev, str):
            lines.append(ev.encode("utf-8"))
        else:
            lines.append(("data: " + json.dumps(ev, ensure_ascii=False)).encode("utf-8"))
        lines.append(b"")
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {"content-type": "text/event-stream; charset=utf-8"}
    resp.iter_lines.return_value = iter(lines)
    return resp


class TestStreamingAllProviders(unittest.TestCase):
    def test_registry_defaults_all_providers_to_streaming_and_supports_overrides(self):
        reg = ModelRegistry({
            "models": ["oai:gpt-5.4"],
            "providers": {
                "oai": {"type": "openai", "api_key": "k"},
                "resp": {"type": "openai-responses", "api_key": "k"},
                "ant": {"type": "anthropic", "api_key": "k"},
                "gem": {"type": "gemini", "api_key": "k"},
                "off_p": {"type": "openai", "api_key": "k", "stream": False},
            },
        })
        self.assertTrue(reg.providers["oai"].default_stream)
        self.assertTrue(reg.providers["resp"].default_stream)
        self.assertTrue(reg.providers["ant"].default_stream)
        self.assertTrue(reg.providers["gem"].default_stream)
        self.assertFalse(reg.providers["off_p"].default_stream)

        reg_disabled = ModelRegistry({
            "stream": False,
            "models": ["oai:gpt-5.4"],
            "providers": {
                "oai": {"type": "openai", "api_key": "k"},
                "on_p": {"type": "gemini", "api_key": "k", "stream": True},
            },
        })
        self.assertFalse(reg_disabled.providers["oai"].default_stream)
        self.assertTrue(reg_disabled.providers["on_p"].default_stream)

    @patch("requests.post")
    def test_openai_chat_completions_sse_text_thinking_tool_calls_and_usage(self, mock_post):
        mock_resp = _sse_mock_response([
            {"choices": [{"index": 0, "delta": {"reasoning_content": "先想一下..."}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {"content": "你好，"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {"content": "世界！"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_abc123", "type": "function", "function": {"name": "get_weather", "arguments": '{"ci'}},
            ]}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": 'ty":"Melbourne"}'}},
                {"index": 1, "id": "call_def456", "type": "function", "function": {"name": "world_time", "arguments": '{"tz":"UTC"}'}},
            ]}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 1500, "completion_tokens": 42, "prompt_tokens_details": {"cached_tokens": 1200}}},
            "data: [DONE]",
        ])
        mock_post.return_value = mock_resp

        client = OpenAIClient(base_url="https://relay.test/v1", api_key="k")
        self.assertTrue(client.default_stream)
        res = client.chat(
            model="gpt-5.4-mini",
            messages=[ChatMessage(role="user", content="hi")],
            tools=[ToolDefinition(name="get_weather", description="w")],
            max_tokens=256,
        )

        self.assertTrue(mock_post.call_args.kwargs["stream"])
        sent = mock_post.call_args.kwargs["json"]
        self.assertTrue(sent["stream"])
        self.assertEqual(sent["stream_options"], {"include_usage": True})
        self.assertEqual(sent["max_completion_tokens"], 256)
        self.assertNotIn("max_tokens", sent)

        self.assertEqual(res.text, "你好，世界！")
        self.assertEqual(res.thinking, "先想一下...")
        self.assertEqual(res.finish_reason, "tool_calls")
        self.assertEqual(len(res.tool_calls), 2)
        self.assertEqual(res.tool_calls[0].id, "call_abc123")
        self.assertEqual(res.tool_calls[0].name, "get_weather")
        self.assertEqual(res.tool_calls[0].arguments, {"city": "Melbourne"})
        self.assertEqual(res.tool_calls[1].name, "world_time")
        self.assertEqual(res.tool_calls[1].arguments, {"tz": "UTC"})
        self.assertEqual(res.usage["prompt_tokens_details"]["cached_tokens"], 1200)
        mock_resp.close.assert_called_once()

    @patch("requests.post")
    def test_openai_retries_without_stream_options_on_400(self, mock_post):
        bad_resp = MagicMock()
        bad_resp.status_code = 400
        bad_resp.text = "Unknown parameter: stream_options"
        ok_resp = _sse_mock_response([
            {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]},
            "data: [DONE]",
        ])
        mock_post.side_effect = [bad_resp, ok_resp]

        client = OpenAIClient(base_url="https://relay.test/v1", api_key="k")
        res = client.chat(model="custom-model", messages=[ChatMessage(role="user", content="hi")])

        self.assertEqual(res.text, "ok")
        self.assertEqual(mock_post.call_count, 2)
        self.assertNotIn("stream_options", mock_post.call_args.kwargs["json"])
        self.assertTrue(mock_post.call_args.kwargs["json"]["stream"])
        bad_resp.close.assert_called_once()
        ok_resp.close.assert_called_once()

    @patch("requests.post")
    def test_openai_json_fallback_when_server_ignores_stream(self, mock_post):
        json_resp = MagicMock()
        json_resp.status_code = 200
        json_resp.headers = {"content-type": "application/json"}
        json_resp.json.return_value = {
            "choices": [{"message": {"content": "plain json fallback"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        mock_post.return_value = json_resp

        client = OpenAIClient(base_url="https://relay.test/v1", api_key="k")
        res = client.chat(model="gpt-5.4", messages=[ChatMessage(role="user", content="hi")])
        self.assertEqual(res.text, "plain json fallback")
        json_resp.close.assert_called_once()

    @patch("requests.post")
    def test_anthropic_sse_thinking_tool_use_citations_and_merged_cache_usage(self, mock_post):
        mock_resp = _sse_mock_response([
            "event: message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 3000,
                        "cache_creation_input_tokens": 200,
                        "output_tokens": 1,
                    },
                },
            },
            "event: content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "分析问题..."}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {
                "type": "web_search_tool_result",
                "tool_use_id": "srv_1",
                "content": [{"type": "web_search_result", "title": "Fallback", "url": "https://fallback.example/a"}],
            }},
            {"type": "content_block_stop", "index": 1},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "答案是"}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": " 42。"}},
            {"type": "content_block_delta", "index": 2, "delta": {
                "type": "citations_delta",
                "citation": {"type": "web_search_result_location", "title": "Reuters", "url": "https://reuters.com/1"},
            }},
            {"type": "content_block_stop", "index": 2},
            {"type": "content_block_start", "index": 3, "content_block": {"type": "tool_use", "id": "toolu_123", "name": "stock", "input": {}}},
            {"type": "content_block_delta", "index": 3, "delta": {"type": "input_json_delta", "partial_json": '{"symbol":'}},
            {"type": "content_block_delta", "index": 3, "delta": {"type": "input_json_delta", "partial_json": '"NVDA"}'}},
            {"type": "content_block_stop", "index": 3},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 88}},
            {"type": "message_stop"},
        ])
        mock_post.return_value = mock_resp

        client = AnthropicClient(base_url="https://relay.test/anthropic", api_key="k")
        self.assertTrue(client.default_stream)
        res = client.chat(model="claude-haiku-5-5", messages=[ChatMessage(role="user", content="查一下")])

        self.assertTrue(mock_post.call_args.kwargs["stream"])
        self.assertTrue(mock_post.call_args.kwargs["json"]["stream"])
        self.assertEqual(res.text, "答案是 42。")
        self.assertEqual(res.thinking, "分析问题...")
        self.assertEqual(res.finish_reason, "tool_use")
        self.assertEqual(len(res.tool_calls), 1)
        self.assertEqual(res.tool_calls[0].id, "toolu_123")
        self.assertEqual(res.tool_calls[0].name, "stock")
        self.assertEqual(res.tool_calls[0].arguments, {"symbol": "NVDA"})
        self.assertEqual(res.citations, [{"title": "Reuters", "url": "https://reuters.com/1", "kind": "citation"}])
        # Merged usage preserves message_start cache tokens AND updates output_tokens from message_delta
        self.assertEqual(res.usage["cache_read_input_tokens"], 3000)
        self.assertEqual(res.usage["input_tokens"], 100)
        self.assertEqual(res.usage["output_tokens"], 88)
        mock_resp.close.assert_called_once()

    @patch("requests.post")
    def test_gemini_sse_stream_generate_content_thought_text_and_tool(self, mock_post):
        mock_resp = _sse_mock_response([
            {
                "candidates": [{
                    "content": {"role": "model", "parts": [{"thought": True, "text": "思考中..."}]},
                }],
            },
            {
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": "今天"}]},
                }],
            },
            {
                "candidates": [{
                    "content": {"role": "model", "parts": [
                        {"text": "晴天"},
                        {"functionCall": {"name": "weather", "args": {"city": "Tokyo"}}},
                    ]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {
                    "promptTokenCount": 500,
                    "cachedContentTokenCount": 400,
                    "candidatesTokenCount": 25,
                    "totalTokenCount": 525,
                },
            },
        ])
        mock_post.return_value = mock_resp

        client = GeminiClient(base_url="https://relay.test/gemini", api_key="k")
        self.assertTrue(client.default_stream)
        res = client.chat(model="gemini-3.5-flash-lite", messages=[ChatMessage(role="user", content="东京天气")])

        called_url = mock_post.call_args.args[0]
        self.assertTrue(called_url.endswith(":streamGenerateContent"))
        self.assertEqual(mock_post.call_args.kwargs["params"], {"key": "k", "alt": "sse"})
        self.assertTrue(mock_post.call_args.kwargs["stream"])

        self.assertEqual(res.text, "今天晴天")
        self.assertEqual(res.thinking, "思考中...")
        self.assertEqual(res.finish_reason, "STOP")
        self.assertEqual(len(res.tool_calls), 1)
        self.assertEqual(res.tool_calls[0].name, "weather")
        self.assertEqual(res.tool_calls[0].arguments, {"city": "Tokyo"})
        self.assertEqual(res.usage["cachedContentTokenCount"], 400)
        mock_resp.close.assert_called_once()

    @patch("requests.post")
    def test_stream_midflight_error_raises_and_closes_response(self, mock_post):
        for client_cls, url, err_chunk in [
            (OpenAIClient, "https://relay.test/v1", {"error": {"message": "upstream reset"}}),
            (AnthropicClient, "https://relay.test/anthropic", {"type": "error", "error": {"type": "overloaded_error"}}),
            (GeminiClient, "https://relay.test/gemini", {"error": {"code": 503, "message": "unavailable"}}),
            (OpenAIResponsesClient, "https://relay.test/v1", {"type": "response.failed", "response": {"error": {"message": "failed"}}}),
        ]:
            with self.subTest(client=client_cls.__name__):
                mock_resp = _sse_mock_response([err_chunk])
                mock_post.return_value = mock_resp
                client = client_cls(base_url=url, api_key="k")
                with self.assertRaises(RuntimeError):
                    client.chat(model="test-model", messages=[ChatMessage(role="user", content="hi")])
                mock_resp.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
