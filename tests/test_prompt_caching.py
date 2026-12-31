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
        self.assertIn("AI 客服式推销收尾", static_sys)
        self.assertIn("【本轮人格口吻锚点", ephemeral_ctx)
        self.assertIn("AI 客服推销式尾巴", ephemeral_ctx)
        self.assertIn("福贺久留美", ephemeral_ctx)
        self.assertIn(kurumi.get_voice_anchor(), ephemeral_ctx)

    @patch("agent.prompts.get_superusers", return_value=["999000"])
    def test_static_system_prompt_is_byte_identical_between_normal_user_and_superuser(self, _mock_su):
        store = MagicMock()
        store.get.return_value = []
        store.list_all.return_value = {}

        msg_norm = _make_msg("10001", "Alice")
        msg_su = _make_msg("999000", "NemoAdmin")

        static_norm, eph_norm = build_prompt_parts(
            msg_norm, store, model_name="gpt-5.4", max_steps=10, tools=[], deferred_tools_catalog="- 扩展: weather(天气)"
        )
        static_su, eph_su = build_prompt_parts(
            msg_su, store, model_name="gpt-5.4", max_steps=10, tools=[], deferred_tools_catalog="- 扩展: weather(天气)"
        )

        # Normal users and superusers MUST share 100% byte-identical static_system for KV-cache hits
        self.assertEqual(static_norm, static_su)
        self.assertIn("扩展工具目录", static_norm)
        # Privilege tier lives strictly inside ephemeral <system-reminder>
        self.assertIn("普通用户", eph_norm)
        self.assertIn("超级管理员", eph_su)

    @patch("agent.tool_registry.is_superuser", side_effect=lambda fe, uid: str(uid) == "999000")
    def test_tool_search_deferred_loading_and_superuser_enforcement(self, _mock_su):
        from agent.builtin_tools import register_builtin_tools
        from agent.superuser_tools import register_superuser_tools

        reg = ToolRegistry()
        reg.register_plugin("weather", "查询中国城市天气")
        reg.register_plugin("currencies", "查询外汇汇率")
        reg.register_plugin("image_gen", "AI 生图与改图")
        reg.register_plugin("oaisearch", "OpenAI 联网搜索")
        register_builtin_tools(reg, MagicMock(), MagicMock(), None)
        register_superuser_tools(reg, MagicMock())

        core_norm = reg.get_core_tools_for_user("onebot", "10001")
        core_su = reg.get_core_tools_for_user("onebot", "999000")
        self.assertEqual([t.name for t in core_norm], [t.name for t in core_su])
        core_names = {t.name for t in core_norm}
        self.assertIn("tool_search", core_names)
        self.assertIn("oaisearch", core_names)
        self.assertNotIn("weather", core_names)
        self.assertNotIn("image_gen", core_names)
        self.assertNotIn("shell", core_names)

        catalog = reg.get_deferred_catalog_text()
        self.assertIn("weather(", catalog)
        self.assertIn("image_gen(", catalog)
        self.assertIn("shell(", catalog)

        # Exact select: mode
        matched, denied = reg.search_deferred_tools_with_meta("select:image_gen,weather", "onebot", "10001")
        self.assertEqual([t.name for t in matched], ["image_gen", "weather"])
        self.assertEqual(denied, [])

        # Chinese keyword / synonym search
        fx_matched, _ = reg.search_deferred_tools_with_meta("查一下日元汇率", "onebot", "10001")
        self.assertIn("currencies", [t.name for t in fx_matched])

        # Non-superuser cannot load superuser tools
        norm_su_matched, norm_denied = reg.search_deferred_tools_with_meta("select:shell,read_document", "onebot", "10001")
        self.assertEqual(norm_su_matched, [])
        self.assertEqual(set(norm_denied), {"shell", "read_document"})

        # Superuser can load superuser tools
        su_matched, su_denied = reg.search_deferred_tools_with_meta("select:shell,read_document", "onebot", "999000")
        self.assertEqual({t.name for t in su_matched}, {"shell", "read_document"})
        self.assertEqual(su_denied, [])

    def test_agent_runner_dynamically_loads_deferred_tool_and_keeps_recent_images_ephemeral(self):
        import os
        import tempfile
        from agent.builtin_tools import register_builtin_tools
        from agent.runner import AgentRunner
        from agent.tool_executor import ToolExecutor
        from nemollm.memory import ConversationMemory
        from nemollm.types import ToolCall
        from runtime import context as rt_context
        from store.conversation_store import ConversationStore
        from store.database import Database
        from store.message_store import MessageStore
        from store.state_store import StateStore

        with tempfile.TemporaryDirectory() as td:
            db = Database(os.path.join(td, "test_runner.sqlite"))
            try:
                state = StateStore(db)
                conv = ConversationStore(db)
                mstore = MessageStore(db)
                old_mstore = getattr(rt_context, "msg_store", None)
                rt_context.msg_store = mstore
                try:
                    # Seed an ambient recent image in the group with a long vision tag
                    mstore.ingest(
                        frontend="onebot", group_id="g_dyn", user_id="u_other", user_name="隔壁群友",
                        text="", imgs=["https://img.example/chart.png"], message_id="m_img",
                    )
                    state.set("img_tags", "global", "https://img.example/chart.png", "这是一张非常详细的K线图分析" * 40)

                    reg = ToolRegistry()
                    reg.register_plugin("weather", "查询城市天气")
                    register_builtin_tools(reg, mstore, state, None)
                    executor = ToolExecutor(reg, None, state, MagicMock())
                    runner = AgentRunner(ConversationMemory(conv), state, reg, executor)

                    seen_tool_lists: list[list[str]] = []
                    seen_step1_user_content = []

                    r1 = MagicMock(text="", tool_calls=[ToolCall(id="tc1", name="tool_search", arguments={"query": "select:weather"})])
                    r2 = MagicMock(text="上海今天晴天！", tool_calls=[])

                    def fake_chat(model, messages, system=None, tools=None, **kwargs):
                        seen_tool_lists.append([t.name for t in (tools or [])])
                        if len(seen_tool_lists) == 1:
                            seen_step1_user_content.append(messages[-1].content)
                            return r1
                        return r2

                    mock_client = MagicMock()
                    mock_client.chat.side_effect = fake_chat

                    with patch("nemollm.registry.get_registry") as mock_get_reg:
                        mock_reg_inst = MagicMock()
                        mock_reg_inst.get_models.return_value = [(mock_client, "gpt-5.4")]
                        mock_get_reg.return_value = mock_reg_inst

                        msg = _make_msg("u_ask", "小明", gid="g_dyn")
                        actions = runner.run(msg, "上海天气怎么样")
                        self.assertEqual(actions[0].text, "上海今天晴天！")

                    # Step 1 should NOT have deferred `weather`; Step 2 MUST have `weather` appended at the end!
                    self.assertEqual(len(seen_tool_lists), 2)
                    self.assertIn("tool_search", seen_tool_lists[0])
                    self.assertNotIn("weather", seen_tool_lists[0])
                    self.assertEqual(seen_tool_lists[1][:-1], seen_tool_lists[0])
                    self.assertEqual(seen_tool_lists[1][-1], "weather")

                    # Ambient recent image was injected into ephemeral <system-reminder>, NOT persisted to SQLite!
                    self.assertIn("https://img.example/chart.png", seen_step1_user_content[0])
                    self.assertIn("<system-reminder>", seen_step1_user_content[0])
                    saved = conv.get_history("agent:onebot:group:g_dyn", max_turns=10)
                    self.assertEqual(len(saved), 2)
                    self.assertNotIn("https://img.example/chart.png", saved[0]["content"])
                    self.assertNotIn("近期发送的图片记录", saved[0]["content"])
                finally:
                    rt_context.msg_store = old_mstore
            finally:
                db.close()

    def test_tool_executor_truncates_bulky_outputs_preserving_internal_keys(self):
        from agent.tool_executor import _truncate_tool_output

        huge = "A" * 15000
        obs = {
            "ok": True,
            "text": "B" * 5000,
            "payload": {"url": "https://example.com", "markdown_content": huge},
            "_raw_actions": [{"kind": "send", "photo_url": "https://img.example/1.png"}],
        }
        clamped = _truncate_tool_output("webfetch", obs)
        # Internal keys strictly preserved untouched
        self.assertEqual(clamped["_raw_actions"], obs["_raw_actions"])
        # Public fields clamped sharply
        public_len = len(json.dumps({k: v for k, v in clamped.items() if not k.startswith("_")}, ensure_ascii=False))
        self.assertLessEqual(public_len, 5200)
        self.assertIn("已省略", clamped["payload"]["markdown_content"])

        # Skill outputs keep higher budget (up to 12,000 chars)
        skill_obs = {"result": "S" * 8000}
        self.assertEqual(len(_truncate_tool_output("skill_gpt_image_prompting", skill_obs)["result"]), 8000)

    def test_live_interturn_chatter_and_affinity_never_evicted_by_huge_user_facts(self):
        import os
        import tempfile
        import time as _time
        from runtime import context as rt_context
        from store.affinity_store import AffinityStore
        from store.database import Database
        from store.message_store import MessageStore
        from store.state_store import StateStore

        with tempfile.TemporaryDirectory() as td:
            db = Database(os.path.join(td, "test_prio.sqlite"))
            try:
                state = StateStore(db)
                mstore = MessageStore(db)
                aff_store = AffinityStore(state)

                # Seed 100 verbose facts (>5,000 chars!) for this user
                huge_facts = [f"第{i:03d}条历史记忆事实：用户非常关注黄金和宏观市场波动以及各种细节参数说明" for i in range(100)]
                state.set("memory", "user_3289982745", "facts", huge_facts)

                # Seed live inter-turn group chatter right before current message
                now = _time.time()
                mstore.ingest(
                    frontend="onebot", group_id="g_live", user_id="u_other", user_name="群友甲",
                    text="这集我有点不敢看了，6.4去哪了", message_id="m_prev", timestamp=now - 30,
                )

                old_db = getattr(rt_context, "db", None)
                old_ms = getattr(rt_context, "msg_store", None)
                old_aff = getattr(rt_context, "affinity_store", None)
                rt_context.db = db
                rt_context.msg_store = mstore
                rt_context.affinity_store = aff_store
                try:
                    msg = _make_msg("3289982745", "故事会大王", gid="g_live")
                    _, eph = build_prompt_parts(
                        msg,
                        state,
                        model_name="gpt-5.4",
                        max_steps=10,
                        tools=[],
                        recent_media_context="【近期聊天图片参考】\n- [图1]: https://img.example/1.png",
                    )
                finally:
                    rt_context.db = old_db
                    rt_context.msg_store = old_ms
                    rt_context.affinity_store = old_aff

                # Live group chatter, recent media, and live affinity MUST NEVER be evicted!
                self.assertIn("【两次交互之间的群聊现场发言】", eph)
                self.assertIn("这集我有点不敢看了", eph)
                self.assertIn("【近期聊天图片参考】", eph)
                self.assertIn("【好感度唯一真值】", eph)
                # Huge user_facts MUST be capped to recent facts rather than consuming 5,000+ chars
                self.assertIn("第099条历史记忆事实", eph)
                self.assertNotIn("第000条历史记忆事实", eph)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
