import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from nemollm.anthropic_client import AnthropicClient
from nemollm.openai_responses_client import OpenAIResponsesClient
from nemollm.registry import ModelRegistry
from nemollm.types import ChatMessage, LLMResponse, ToolCall, ToolDefinition
from plugins import antsearch, oaisearch


class TestOpenAIResponsesClient(unittest.TestCase):
    @patch("requests.post")
    def test_web_search_non_streaming_and_citations(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "id": "resp_1",
            "status": "completed",
            "usage": {"input_tokens": 20, "output_tokens": 40},
            "output": [
                {
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "sources": [
                            {"type": "url", "url": "https://example.com/fallback"}
                        ],
                    },
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "最新消息在这里 ([example.com](https://example.com/news?id=1&utm_source=openai))",
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "title": "Example News",
                                    "url": "https://example.com/news?id=1&utm_source=openai",
                                },
                                {
                                    "type": "url_citation",
                                    "title": "Duplicate",
                                    "url": "https://example.com/news?id=1&utm_source=openai",
                                },
                            ],
                        }
                    ],
                },
            ],
        }
        mock_post.return_value = mock_resp

        client = OpenAIResponsesClient(base_url="https://relay.test/v1", api_key="k", default_stream=False)
        res = client.chat(
            model="gpt-6.2-sol",
            messages=[ChatMessage(role="user", content="查新闻")],
            tools=[{"type": "web_search"}],
            include=["web_search_call.action.sources"],
            max_tokens=512,
        )

        sent = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent["tools"], [{"type": "web_search"}])
        self.assertEqual(sent["max_output_tokens"], 512)
        self.assertNotIn("max_tokens", sent)
        self.assertEqual(res.finish_reason, "stop")
        self.assertEqual(len(res.citations), 1)
        self.assertEqual(res.citations[0]["title"], "Example News")
        self.assertEqual(res.citations[0]["url"], "https://example.com/news?id=1")

    @patch("requests.post")
    def test_web_search_streaming_sse_events(self, mock_post):
        completed_payload = {
            "id": "resp_stream_1",
            "status": "completed",
            "usage": {"input_tokens": 10, "output_tokens": 15},
            "output": [
                {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "Checking weather..."}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "墨尔本今天 21°C 小雨。",
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "title": "BOM Weather",
                                    "url": "https://bom.gov.au/vic?utm_source=openai",
                                }
                            ],
                        }
                    ],
                },
            ],
        }
        sse_lines = [
            b"event: response.created",
            b'data: {"type":"response.created","response":{"id":"resp_stream_1"}}',
            b"",
            b"event: response.reasoning_summary_text.delta",
            b'data: {"type":"response.reasoning_summary_text.delta","delta":"Checking weather..."}',
            b"",
            b"event: response.output_text.delta",
            b'data: {"type":"response.output_text.delta","delta":"\xe5\xa2\xa8\xe5\xb0\x94\xe6\x9c\xac"}',
            b"",
            b"event: response.completed",
            ("data: " + json.dumps({"type": "response.completed", "response": completed_payload})).encode("utf-8"),
            b"",
            b"data: [DONE]",
        ]

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.iter_lines.return_value = iter(sse_lines)
        mock_post.return_value = mock_resp

        client = OpenAIResponsesClient(
            base_url="https://relay.test/v1", api_key="k", default_stream=True
        )
        res = client.chat(
            model="gpt-6.2-sol",
            messages=[ChatMessage(role="user", content="墨尔本天气")],
            tools=[{"type": "web_search"}],
        )

        self.assertTrue(mock_post.call_args.kwargs["stream"])
        self.assertTrue(mock_post.call_args.kwargs["json"]["stream"])
        self.assertEqual(res.text, "墨尔本今天 21°C 小雨。")
        self.assertEqual(res.thinking, "Checking weather...")
        self.assertEqual(res.citations[0]["url"], "https://bom.gov.au/vic")
        self.assertEqual(res.usage, {"input_tokens": 10, "output_tokens": 15})
        mock_resp.close.assert_called_once()

    @patch("requests.post")
    def test_streaming_empty_completed_output_uses_done_items_for_citations(self, mock_post):
        sse_lines = [
            ("data: " + json.dumps({
                "type": "response.output_item.done",
                "item": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{
                        "type": "output_text",
                        "text": "最新科技新闻摘要。",
                        "annotations": [{
                            "type": "url_citation",
                            "title": "Axios Tech",
                            "url": "https://axios.com/tech?utm_source=openai",
                        }],
                    }],
                },
            })).encode("utf-8"),
            ("data: " + json.dumps({
                "type": "response.completed",
                "response": {"id": "resp_empty_out", "status": "completed", "output": [], "usage": {"total_tokens": 30}},
            })).encode("utf-8"),
        ]
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.iter_lines.return_value = iter(sse_lines)
        mock_post.return_value = mock_resp

        client = OpenAIResponsesClient(base_url="https://relay.test/v1", api_key="k", default_stream=True)
        res = client.chat(model="gpt-6-luna", messages=[ChatMessage(role="user", content="新闻")], tools=[{"type": "web_search"}])

        self.assertEqual(res.text, "最新科技新闻摘要。")
        self.assertEqual(len(res.citations), 1)
        self.assertEqual(res.citations[0]["title"], "Axios Tech")
        self.assertEqual(res.citations[0]["url"], "https://axios.com/tech")
        self.assertEqual(res.usage, {"total_tokens": 30})

    @patch("requests.post")
    def test_function_call_serialization_and_roundtrip(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "id": "resp_fc",
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call_747d4151b2b9477695190e5078627366",
                    "name": "get_weather",
                    "arguments": '{"city":"Tokyo"}',
                }
            ],
        }
        mock_post.return_value = mock_resp

        tool = ToolDefinition(
            name="get_weather",
            description="Get weather",
            parameters={"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        )
        client = OpenAIResponsesClient(base_url="https://relay.test/v1", api_key="k", default_stream=False)
        msgs = [
            ChatMessage(
                role="user",
                content=[
                    {"type": "text", "text": "Check Tokyo"},
                    {"type": "image_url", "image_url": {"url": "https://img.test/a.png"}},
                ],
            ),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="call_747d4151b2b9477695190e5078627366", name="get_weather", arguments={"city": "Tokyo"})],
            ),
            ChatMessage(role="tool", tool_call_id="call_747d4151b2b9477695190e5078627366", content="Sunny 15C"),
        ]

        res = client.chat(model="gpt-6-luna", messages=msgs, tools=[tool])
        sent = mock_post.call_args.kwargs["json"]

        self.assertEqual(sent["tools"][0]["type"], "function")
        self.assertEqual(sent["tools"][0]["name"], "get_weather")
        self.assertNotIn("function", sent["tools"][0])

        self.assertEqual(sent["input"][0]["content"][0]["type"], "input_text")
        self.assertEqual(sent["input"][0]["content"][1], {"type": "input_image", "image_url": "https://img.test/a.png"})
        self.assertEqual(sent["input"][1]["type"], "function_call")
        self.assertEqual(sent["input"][1]["call_id"], "call_747d4151b2b9477695190e5078627366")
        self.assertEqual(sent["input"][2]["type"], "function_call_output")
        self.assertEqual(sent["input"][2]["call_id"], "call_747d4151b2b9477695190e5078627366")
        self.assertEqual(sent["input"][2]["output"], "Sunny 15C")

        self.assertEqual(res.finish_reason, "tool_calls")
        self.assertEqual(len(res.tool_calls), 1)
        self.assertEqual(res.tool_calls[0].id, "call_747d4151b2b9477695190e5078627366")
        self.assertEqual(res.tool_calls[0].name, "get_weather")
        self.assertEqual(res.tool_calls[0].arguments, {"city": "Tokyo"})

    def test_registry_passes_stream_flag_to_responses_client(self):
        reg = ModelRegistry({
            "models": ["resp-p:gpt-6.2-sol"],
            "providers": {
                "resp-p": {
                    "type": "openai-responses",
                    "base_url": "https://relay.test/v1",
                    "api_key": "k",
                    "stream": True,
                }
            },
        })
        client, model = reg.get_client("resp-p:gpt-6.2-sol")
        self.assertIsInstance(client, OpenAIResponsesClient)
        self.assertTrue(client.default_stream)
        self.assertEqual(model, "gpt-6.2-sol")


class TestAnthropicClientWebSearch(unittest.TestCase):
    @patch("requests.post")
    def test_anthropic_server_web_search_tool_and_citations(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "content": [
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "melbourne"}},
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_1",
                    "content": [
                        {"type": "web_search_result", "title": "Fallback Src", "url": "https://fallback.example/1"}
                    ],
                },
                {
                    "type": "text",
                    "text": "墨尔本今天多云有阵雨，最高 22°C。",
                    "citations": [
                        {
                            "type": "web_search_result_location",
                            "title": "BOM Forecast",
                            "url": "https://bom.gov.au/melb",
                            "cited_text": "22C rain",
                        },
                        {
                            "type": "web_search_result_location",
                            "title": "BOM Forecast dup",
                            "url": "https://bom.gov.au/melb",
                            "cited_text": "wind",
                        },
                    ],
                },
            ],
        }
        mock_post.return_value = mock_resp

        client = AnthropicClient(base_url="https://relay.test/anthropic", api_key="k", default_stream=False)
        ws_tool = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}
        res = client.chat(
            model="claude-haiku-5-5",
            messages=[ChatMessage(role="user", content="墨尔本天气")],
            tools=[ws_tool],
        )

        sent = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent["tools"], [ws_tool])
        self.assertEqual(res.text, "墨尔本今天多云有阵雨，最高 22°C。")
        self.assertEqual(len(res.citations), 1)
        self.assertEqual(res.citations[0]["title"], "BOM Forecast")
        self.assertEqual(res.citations[0]["url"], "https://bom.gov.au/melb")


class TestOAISearchPlugin(unittest.TestCase):
    def test_empty_query_returns_400(self):
        out = oaisearch.run_oai_search("   ")
        self.assertTrue(out.startswith("400: nemo: "))

    @patch("plugins.oaisearch.get_client")
    def test_success_formats_answer_and_cleans_utm(self, mock_get_client):
        fake_client = MagicMock()
        fake_client.chat.return_value = LLMResponse(
            text="今日焦点：AI 进展 ([axios.com](https://axios.com/story?utm_source=openai))。",
            citations=[
                {"title": "Axios Report", "url": "https://axios.com/story", "kind": "citation"},
            ],
        )
        mock_get_client.return_value = (fake_client, "gpt-6.2-sol")

        replies = []
        msg = SimpleNamespace(
            request=SimpleNamespace(args="AI 最新新闻"),
            reply=lambda text, **kw: replies.append(text),
        )
        oaisearch.bot_execute(msg, {})

        self.assertEqual(len(replies), 1)
        out = replies[0]
        self.assertIn("【OpenAI 联网搜索结果】", out)
        self.assertNotIn("utm_source=openai", out)
        self.assertIn("【参考来源】", out)
        self.assertIn("[1] Axios Report: https://axios.com/story", out)

    @patch("plugins.oaisearch.get_client")
    def test_default_model_and_optional_fallback(self, mock_get_client):
        fake_client = MagicMock()
        err_resp = MagicMock()
        err_resp.status_code = 429
        err_resp.text = "rate limit"
        fake_client.chat.side_effect = requests.HTTPError("429", response=err_resp)
        mock_get_client.side_effect = lambda mid: (fake_client, mid.split(":", 1)[1])

        # Default: gpt-6-luna only, no fallback
        out_429 = oaisearch.run_oai_search("test default")
        self.assertTrue(out_429.startswith("429: nemo: "))
        self.assertEqual(fake_client.chat.call_count, 1)
        self.assertEqual(fake_client.chat.call_args_list[0].kwargs["model"], "gpt-6-luna")

        # When fallback_model is explicitly configured, primary 429 falls back cleanly
        fake_client.chat.reset_mock()
        fake_client.chat.side_effect = [
            requests.HTTPError("429", response=err_resp),
            LLMResponse(
                text="降级模型返回的结果。",
                citations=[{"title": "Fallback Ref", "url": "https://ref.test/1", "kind": "citation"}],
            ),
        ]
        out = oaisearch.run_oai_search("test fallback", config={"fallback_model": "gpt-6.2-sol"})
        self.assertIn("降级模型返回的结果。", out)
        self.assertIn("[1] Fallback Ref: https://ref.test/1", out)
        self.assertEqual(fake_client.chat.call_count, 2)
        self.assertEqual(fake_client.chat.call_args_list[0].kwargs["model"], "gpt-6-luna")
        self.assertEqual(fake_client.chat.call_args_list[1].kwargs["model"], "gpt-6.2-sol")

        fake_client.chat.reset_mock()
        fake_client.chat.side_effect = requests.Timeout("timed out")
        out_504 = oaisearch.run_oai_search("test")
        self.assertTrue(out_504.startswith("504: nemo: "))
        self.assertEqual(fake_client.chat.call_count, 1)


class TestAntSearchPlugin(unittest.TestCase):
    def test_empty_query_returns_400(self):
        out = antsearch.run_ant_search("  ")
        self.assertTrue(out.startswith("400: nemo: "))

    @patch("plugins.antsearch.get_client")
    def test_success_and_citations(self, mock_get_client):
        fake_client = MagicMock()
        fake_client.chat.return_value = LLMResponse(
            text="Claude 检索到的最新结论。",
            citations=[
                {"title": "Reuters Tech", "url": "https://reuters.com/tech/1", "kind": "citation"},
            ],
        )
        mock_get_client.return_value = (fake_client, "claude-haiku-5-5")

        replies = []
        msg = SimpleNamespace(
            request=SimpleNamespace(args="最新科技动态"),
            reply=lambda text, **kw: replies.append(text),
        )
        antsearch.bot_execute(msg, {})

        self.assertEqual(len(replies), 1)
        out = replies[0]
        self.assertIn("【Anthropic 联网搜索结果】", out)
        self.assertIn("Claude 检索到的最新结论。", out)
        self.assertIn("[1] Reuters Tech: https://reuters.com/tech/1", out)

    @patch("plugins.antsearch.get_client")
    def test_default_haiku_and_optional_sonnet_fallback(self, mock_get_client):
        fake_client = MagicMock()
        err_resp = MagicMock()
        err_resp.status_code = 429
        err_resp.text = "rate limit"
        fake_client.chat.side_effect = requests.HTTPError("429", response=err_resp)
        mock_get_client.side_effect = lambda mid: (fake_client, mid.split(":", 1)[1])

        # Default: claude-haiku-5-5 only, no fallback
        out_429 = antsearch.run_ant_search("default test")
        self.assertTrue(out_429.startswith("429: nemo: "))
        self.assertEqual(fake_client.chat.call_count, 1)
        self.assertEqual(fake_client.chat.call_args_list[0].kwargs["model"], "claude-haiku-5-5")

        # Optional fallback when configured
        fake_client.chat.reset_mock()
        fake_client.chat.side_effect = [
            requests.HTTPError("429", response=err_resp),
            LLMResponse(text="Sonnet 5.5 降级结果。"),
        ]
        out = antsearch.run_ant_search("fallback test", config={"fallback_model": "claude-sonnet-5-5"})
        self.assertIn("Sonnet 5.5 降级结果。", out)
        self.assertEqual(fake_client.chat.call_count, 2)
        self.assertEqual(fake_client.chat.call_args_list[0].kwargs["model"], "claude-haiku-5-5")
        self.assertEqual(fake_client.chat.call_args_list[1].kwargs["model"], "claude-sonnet-5-5")


if __name__ == "__main__":
    unittest.main()
