import io
import json
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw

from agent.prompts import build_prompt_parts, build_system_prompt
from agent.tool_registry import ToolRegistry
from agent.vision_tagger import _prepare_image, async_tag_images
from core.feed_service import GATEKEEPER_SYSTEM_PROMPT
from core.message import Message
from nemollm.anthropic_client import AnthropicClient
from nemollm.gemini_client import GeminiClient
from nemollm.openai_client import OpenAIClient
from nemollm.types import ChatMessage, LLMResponse, ToolDefinition


def _make_msg(uid: str, uname: str, gid: str = "1001") -> Message:
    return Message({
        "frontend": "onebot",
        "context": {
            "group_id": gid,
            "group_name": "测试群",
            "user_id": uid,
            "user_name": uname,
            "message_id": f"m_{uid}",
            "self_id": "999999",
        },
        "request": {"command": "", "args": "你好", "imgs": []},
    })


def _make_pattern_image_bytes(w: int, h: int, fmt: str = "PNG", quality: int = 90) -> bytes:
    """Create a non-trivial patterned image so dHash is distinct and deterministic."""
    img = Image.new("RGB", (w, h), (240, 240, 240))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, w // 2, h // 2], fill=(20, 60, 180))
    draw.ellipse([w // 3, h // 3, int(w * 0.9), int(h * 0.9)], fill=(220, 80, 40))
    draw.line([0, h, w, 0], fill=(10, 160, 50), width=max(2, w // 32))
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=quality)
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


class TestPromptCachingArchitecture(unittest.TestCase):
    def test_agent_static_system_prompt_is_byte_identical_across_users_and_turns(self):
        store = MagicMock()
        store.get.return_value = []
        store.list_all.return_value = {}

        msg_a = _make_msg("10001", "Alice")
        msg_b = _make_msg("10002", "Bob")

        static_a, eph_a = build_prompt_parts(msg_a, store, model_name="gpt-5.4", max_steps=10, tools=[])
        static_b, eph_b = build_prompt_parts(msg_b, store, model_name="gpt-5.4", max_steps=10, tools=[])

        # Static prefix must be 100% byte-identical across different speakers and timestamps!
        self.assertEqual(static_a, static_b)
        self.assertNotIn("当前系统时间", static_a)
        self.assertNotIn("Alice", static_a)
        self.assertNotIn("Bob", static_a)

        # Volatile info lives strictly inside ephemeral <system-reminder>
        self.assertTrue(eph_a.startswith("<system-reminder>"))
        self.assertIn("当前系统时间", eph_a)
        self.assertIn("Alice", eph_a)
        self.assertIn("Bob", eph_b)

        # Backward-compatible wrapper still combines both
        combined = build_system_prompt(msg_a, store, model_name="gpt-5.4", max_steps=10, tools=[])
        self.assertIn("Alice", combined)
        self.assertIn("当前系统时间", combined)

    def test_tool_registry_returns_deterministically_sorted_tools(self):
        reg = ToolRegistry()
        for name in ("zeta_tool", "alpha_tool", "mid_tool"):
            reg.register_plugin(name, f"desc {name}")
        tools = reg.get_tools_for_user("onebot", "12345")
        self.assertEqual([t.name for t in tools], ["alpha_tool", "mid_tool", "zeta_tool"])

    @patch("requests.post")
    def test_openai_client_cache_params_gated_to_openai_models(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2000, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 1500}},
        }
        mock_post.return_value = mock_resp

        client = OpenAIClient(base_url="https://relay.test/v1", api_key="k")

        # OpenAI GPT-5.4-mini receives prompt_cache_key & retention
        client.chat(
            model="gpt-5.4-mini",
            messages=[ChatMessage(role="user", content="hi")],
            cache_key="gatekeeper:jinshi",
            cache_retention="24h",
        )
        sent_oai = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent_oai["prompt_cache_key"], "gatekeeper:jinshi")
        self.assertEqual(sent_oai["prompt_cache_retention"], "24h")

        # Non-OpenAI fallback model (GLM / DeepSeek) must NOT receive OpenAI-only prompt_cache_* params
        client.chat(
            model="glm-5.3:max",
            messages=[ChatMessage(role="user", content="hi")],
            cache_key="gatekeeper:jinshi",
            cache_retention="24h",
        )
        sent_glm = mock_post.call_args.kwargs["json"]
        self.assertNotIn("prompt_cache_key", sent_glm)
        self.assertNotIn("prompt_cache_retention", sent_glm)

    @patch("requests.post")
    def test_anthropic_client_attaches_ephemeral_cache_breakpoints(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "content": [{"type": "text", "text": "done"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 50, "cache_read_input_tokens": 1200, "output_tokens": 5},
        }
        mock_post.return_value = mock_resp

        client = AnthropicClient(base_url="https://relay.test/anthropic", api_key="k")
        long_sys = "Static system prompt instruction. " * 30
        tools = [ToolDefinition(name="t1", description="d1"), ToolDefinition(name="t2", description="d2")]
        msgs = [
            ChatMessage(role="user", content="turn 1"),
            ChatMessage(role="assistant", content="reply 1"),
            ChatMessage(role="user", content="turn 2"),
        ]
        client.chat(
            model="claude-haiku-5-5",
            messages=msgs,
            system=long_sys,
            tools=tools,
            cache_key="agent:group:1",
            cache_retention="24h",
        )
        sent = mock_post.call_args.kwargs["json"]
        self.assertNotIn("cache_key", sent)
        self.assertNotIn("prompt_cache_key", sent)
        # System block marked with cache_control
        self.assertIsInstance(sent["system"], list)
        self.assertEqual(sent["system"][0]["cache_control"], {"type": "ephemeral"})
        # Last tool marked with cache_control
        self.assertEqual(sent["tools"][-1]["cache_control"], {"type": "ephemeral"})
        # Penultimate message (end of history) marked with cache_control
        self.assertEqual(sent["messages"][-2]["content"][0]["cache_control"], {"type": "ephemeral"})

    @patch("requests.post")
    def test_gemini_client_strips_openai_cache_kwargs(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]
        }
        mock_post.return_value = mock_resp

        client = GeminiClient(base_url="https://relay.test/gemini", api_key="k")
        client.chat(
            model="gemini-3.5-flash-lite",
            messages=[ChatMessage(role="user", content="hi")],
            cache_key="gatekeeper:test",
            cache_retention="24h",
        )
        sent = mock_post.call_args.kwargs["json"]
        self.assertNotIn("cache_key", sent)
        self.assertNotIn("cache_retention", sent)

    def test_vision_prepare_image_resizes_large_and_low_detail_for_stickers(self):
        big_png = _make_pattern_image_bytes(2048, 1536, fmt="PNG")
        b64_big, sha_big, dhash_big, detail_big = _prepare_image(big_png, max_dim=1024)
        self.assertEqual(detail_big, "auto")
        self.assertEqual(len(sha_big), 64)
        self.assertEqual(len(dhash_big), 16)
        import base64
        with Image.open(io.BytesIO(base64.b64decode(b64_big))) as out_img:
            self.assertLessEqual(max(out_img.width, out_img.height), 1024)

        tiny_sticker = _make_pattern_image_bytes(160, 160, fmt="PNG")
        _, _, _, detail_tiny = _prepare_image(tiny_sticker, max_dim=1024)
        self.assertEqual(detail_tiny, "low")

    @patch("agent.vision_tagger._fetch_image_bytes")
    @patch("agent.vision_tagger.get_registry")
    @patch("agent.vision_tagger.backend_config", {"llm": {"vision_model": ["p:gpt-5.4-mini"]}})
    def test_vision_tagger_dedups_by_sha256_and_dhash_across_different_urls(self, mock_get_reg, mock_fetch):
        mem_kv: dict[tuple[str, str, str], str] = {}
        store = MagicMock()
        store.get.side_effect = lambda ns, sc, k, default=None: mem_kv.get((ns, sc, k), default)
        store.set.side_effect = lambda ns, sc, k, v: mem_kv.__setitem__((ns, sc, k), v)

        fake_client = MagicMock()
        fake_client.chat.return_value = LLMResponse(text="测试图案描述")
        fake_reg = MagicMock()
        fake_reg.providers = {"p": fake_client}
        mock_get_reg.return_value = fake_reg

        raw_png = _make_pattern_image_bytes(600, 600, fmt="PNG")
        reencoded_jpg = _make_pattern_image_bytes(600, 600, fmt="JPEG", quality=75)

        # 1st URL: cold miss -> calls Vision LLM once
        mock_fetch.return_value = raw_png
        async_tag_images(["https://qq.example/img?rkey=AAA"], "m1", store)
        self.assertEqual(fake_client.chat.call_count, 1)

        # 2nd URL (same bytes, different QQ rkey): SHA256 cache hit -> 0 LLM calls!
        mock_fetch.return_value = raw_png
        async_tag_images(["https://qq.example/img?rkey=BBB"], "m2", store)
        self.assertEqual(fake_client.chat.call_count, 1)
        self.assertEqual(mem_kv[("img_tags", "global", "https://qq.example/img?rkey=BBB")], "测试图案描述")

        # 3rd URL (re-compressed JPEG of same image): perceptual dHash cache hit -> 0 LLM calls!
        mock_fetch.return_value = reencoded_jpg
        async_tag_images(["https://qq.example/img?rkey=CCC"], "m3", store)
        self.assertEqual(fake_client.chat.call_count, 1)
        self.assertEqual(mem_kv[("img_tags", "global", "https://qq.example/img?rkey=CCC")], "测试图案描述")

    def test_gatekeeper_system_prompt_is_static_and_mentions_json(self):
        self.assertIn("JSON", GATEKEEPER_SYSTEM_PROMPT)
        self.assertIn("should_forward", GATEKEEPER_SYSTEM_PROMPT)
        self.assertIn("is_duplicate", GATEKEEPER_SYSTEM_PROMPT)

    def test_cyber_mate_lore_consolidation_and_rolling_ingest(self):
        import os
        import tempfile
        from agent.exploration_job import (
            EVERGREEN_HEADER,
            MAX_RECENT_BLOCKS,
            RECENT_HEADER,
            consolidate_cyber_mate_lore,
            ingest_into_cyber_mate_lore,
        )

        with tempfile.TemporaryDirectory() as td:
            lore_p = os.path.join(td, "cyber_mate_lore.md")
            arch_p = os.path.join(td, "archive.md")

            # Seed legacy file with 10 daily blocks (> MAX_RECENT_BLOCKS=7)
            legacy_blocks = []
            for d in range(1, 11):
                legacy_blocks.append(
                    f"### 【夜间自动探索新增语料 (2026-12-{d:02d} 00:30) (话题: 全站热门)】\n\n"
                    f"#### 话题核心态势与焦点：\n* **[话题{d}]**: 讨论内容{d}\n\n"
                    f"#### 最新流行切口与短句：\n- \"老梗{d}\"\n\n"
                    f"#### 最新实战情境与神回复：\n* **【情境：场景{d}】**\n  > “回复{d}”\n"
                )
            with open(lore_p, "w", encoding="utf-8") as f:
                f.write("### 一、 核心底稿\n- 固定梗\n\n" + "\n\n".join(legacy_blocks))

            res = consolidate_cyber_mate_lore(lore_path=lore_p, archive_path=arch_p)
            self.assertTrue(res["ok"])
            self.assertEqual(res["phrases_count"], 10)
            self.assertEqual(res["recent_blocks_count"], MAX_RECENT_BLOCKS)
            self.assertEqual(res["archived_legacy_blocks"], 10)

            with open(lore_p, encoding="utf-8") as f:
                consolidated = f.read()
            self.assertIn(EVERGREEN_HEADER, consolidated)
            self.assertIn(RECENT_HEADER, consolidated)
            # All 10 catchphrases preserved in evergreen pool (even day 1!)
            self.assertIn("「老梗1」", consolidated)
            self.assertIn("「老梗10」", consolidated)
            # Old topic/scenario from day 1 rolled out of active lore, preserved in archive
            self.assertNotIn("讨论内容1\n", consolidated)
            self.assertIn("讨论内容10", consolidated)
            with open(arch_p, encoding="utf-8") as f:
                archive_text = f.read()
            self.assertIn("讨论内容1", archive_text)

            # Ingest one more day: dedups existing phrase, rolls recent window to 7
            n_p, n_m = ingest_into_cyber_mate_lore(
                {
                    "topic_summaries": [{"topic": "新话题11", "summary": "讨论内容11"}],
                    "new_catchphrases": ["老梗1", "全新热梗11"],
                    "new_memes": [{"situation": "场景11", "quote": "回复11"}],
                },
                topic_label="全站热门",
                lore_path=lore_p,
                archive_path=arch_p,
            )
            self.assertEqual(n_p, 1)  # "老梗1" deduped!
            self.assertEqual(n_m, 1)
            with open(lore_p, encoding="utf-8") as f:
                updated = f.read()
            self.assertIn("「全新热梗11」", updated)
            self.assertEqual(updated.count("### 【夜间自动探索新增语料"), MAX_RECENT_BLOCKS)
            with open(arch_p, encoding="utf-8") as f:
                self.assertIn("全新热梗11", f.read())

    def test_ephemeral_reminder_contains_persona_voice_anchor_and_no_disclaimer(self):
        import os
        from core.message import Message
        from store.persona_store import PersonaStore

        state = MagicMock()
        state.get.side_effect = lambda ns, sc, k, default=None: "kurumi" if (ns == "persona" and k == "active_id") else default
        state.list_all.return_value = {}

        ps = PersonaStore(os.path.join(os.path.dirname(os.path.dirname(__file__)), "personas"), state)
        kurumi = ps.get_persona("kurumi")
        self.assertIsNotNone(kurumi)
        self.assertIn("福贺久留美", kurumi.get_voice_anchor())

        msg = Message({
            "frontend": "onebot",
            "context": {"group_id": "1064595974", "group_name": "基金群", "user_id": "12345", "user_name": "韭菜", "message_id": "m1"},
            "request": {"command": "", "args": "看看黄金", "imgs": [], "raw_message": "看看黄金"},
        })
        static_sys, ephemeral_ctx = build_prompt_parts(msg, state, model_name="gpt-5.4", max_steps=10, tools=[])
        self.assertNotIn("【投资免责声明】", static_sys)
        self.assertIn("【本轮人格口吻锚点", ephemeral_ctx)
        self.assertIn("福贺久留美", ephemeral_ctx)
        self.assertIn(kurumi.get_voice_anchor(), ephemeral_ctx)


if __name__ == "__main__":
    unittest.main()
