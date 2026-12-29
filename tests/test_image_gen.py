import base64
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.message import Message
from plugins import image_gen


def _png_bytes(width: int = 64, height: int = 64, color=(255, 160, 0)) -> bytes:
    im = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_msg(args: str, command: str = "画图", imgs: list[str] | None = None, is_agent: bool = False):
    msg = Message({
        "frontend": "onebot",
        "context": {"group_id": "1001", "user_id": "888", "user_name": "tester", "message_id": "m1"},
        "request": {
            "command": command,
            "args": args,
            "imgs": imgs or [],
            "raw_message": args,
            "is_agent": is_agent,
        },
    })
    replies: list[dict] = []

    def _capture_reply(raw_message="", **kwargs):
        replies.append({"text": raw_message, **kwargs})

    msg.reply = _capture_reply
    return msg, replies


FAKE_LLM_CFG = {
    "llm": {
        "timeout": 300,
        "image_gen_model": [
            "nemo-axonhub-openai:gpt-image-2.6-sunburst",
            "nemo-axonhub-openai:gpt-image-2.5-sunburst",
        ],
        "providers": {
            "nemo-axonhub-openai-api": {
                "type": "openai",
                "base_url": "http://127.0.0.1:8090/v1",
                "api_key": "api-key-should-not-be-used",
            },
            "nemo-axonhub-openai": {
                "type": "openai",
                "base_url": "http://127.0.0.1:8090/v1",
                "api_key": "relay-key-ok",
            },
        },
    }
}


class TestImageGenPlugin(unittest.TestCase):
    def test_provider_resolution_prefers_non_api_relay(self):
        with patch.object(image_gen, "backend_config", FAKE_LLM_CFG):
            targets = image_gen._resolve_targets()
            self.assertEqual(len(targets), 2)
            self.assertEqual(targets[0][0], "nemo-axonhub-openai")
            self.assertEqual(targets[0][3], "gpt-image-2.6-sunburst")
            self.assertEqual(targets[1][3], "gpt-image-2.5-sunburst")

            # Fast mode puts flare first while preserving 2.6-sunburst fallback
            fast_targets = image_gen._resolve_targets(fast=True)
            self.assertEqual(fast_targets[0][3], "gpt-image-2.6-flare")
            self.assertEqual(fast_targets[1][3], "gpt-image-2.6-sunburst")

        # Even if image_gen_model omits provider prefix, never picks *-api provider when non-api exists
        cfg_no_prefix = {
            "llm": {
                "image_gen_model": "gpt-image-2.6-sunburst",
                "providers": {
                    "nemo-axonhub-openai-api": {"type": "openai", "base_url": "http://a/v1", "api_key": "k_api"},
                    "custom-relay": {"type": "openai", "base_url": "http://b/v1", "api_key": "k_relay"},
                },
            }
        }
        with patch.object(image_gen, "backend_config", cfg_no_prefix):
            t2 = image_gen._resolve_targets()
            self.assertEqual(t2[0][0], "custom-relay")
            self.assertEqual(t2[0][3], "gpt-image-2.6-sunburst")

    def test_parse_cli_flags_and_json_args(self):
        p_cli = image_gen._parse_args("--size 1536x1024 --quality high --bg transparent --flare 赛博朋克猫")
        self.assertEqual(p_cli["size"], "1536x1024")
        self.assertEqual(p_cli["quality"], "high")
        self.assertEqual(p_cli["background"], "transparent")
        self.assertTrue(p_cli["fast"])
        self.assertEqual(p_cli["prompt"], "赛博朋克猫")

        p_json = image_gen._parse_args(json.dumps({
            "prompt": "换个夕阳背景",
            "image_urls": ["https://example.com/a.jpg"],
            "size": "1024x1536",
            "quality": "low",
        }))
        self.assertEqual(p_json["prompt"], "换个夕阳背景")
        self.assertEqual(p_json["image_urls"], ["https://example.com/a.jpg"])
        self.assertEqual(p_json["size"], "1024x1536")
        self.assertEqual(p_json["quality"], "low")

    def test_empty_prompt_and_edit_without_image_return_400(self):
        msg, replies = _make_msg("   ", command="画图")
        image_gen.bot_execute(msg, {})
        self.assertTrue(replies[0]["text"].startswith("400: nemo: "))

        msg2, replies2 = _make_msg("把背景换成海边", command="改图", imgs=[])
        image_gen.bot_execute(msg2, {})
        self.assertTrue(replies2[0]["text"].startswith("400: nemo: "))

    @patch("plugins.image_gen.requests.post")
    def test_text_to_image_non_streaming_and_fallback_on_429(self, mock_post):
        out_b64 = base64.b64encode(_png_bytes(128, 96)).decode("utf-8")

        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.text = "rate limited"
        resp_429.raise_for_status.side_effect = requests.HTTPError("429", response=resp_429)

        resp_ok = MagicMock()
        resp_ok.status_code = 200
        resp_ok.json.return_value = {
            "data": [{"b64_json": out_b64, "size": "1024x1024"}],
            "usage": {"total_tokens": 350},
        }
        mock_post.side_effect = [resp_429, resp_ok]

        with patch.object(image_gen, "backend_config", FAKE_LLM_CFG):
            msg, replies = _make_msg("--size 1024x1024 --quality low 一只橘猫")
            image_gen.bot_execute(msg, {})

        self.assertEqual(mock_post.call_count, 2)
        first_json = mock_post.call_args_list[0].kwargs["json"]
        second_json = mock_post.call_args_list[1].kwargs["json"]
        # Must NOT send stream=True to AxonHub images endpoint!
        self.assertNotIn("stream", first_json)
        self.assertEqual(first_json["model"], "gpt-image-2.6-sunburst")
        self.assertEqual(second_json["model"], "gpt-image-2.5-sunburst")
        self.assertEqual(mock_post.call_args_list[0].kwargs["headers"]["Authorization"], "Bearer relay-key-ok")

        self.assertEqual(len(replies), 1)
        photo_path = replies[0]["photo_url"]
        self.assertTrue(os.path.isfile(photo_path))
        self.assertEqual(msg.payload["model"], "gpt-image-2.5-sunburst")
        self.assertEqual(msg.payload["mode"], "generate")
        os.unlink(photo_path)

    @patch("plugins.image_gen.requests.post")
    def test_image_to_image_edit_uses_edits_endpoint_and_rejects_bad_ref(self, mock_post):
        out_b64 = base64.b64encode(_png_bytes(100, 100, (0, 200, 120))).decode("utf-8")
        resp_ok = MagicMock()
        resp_ok.status_code = 200
        resp_ok.json.return_value = {"data": [{"b64_json": out_b64, "size": "1024x1024"}]}
        mock_post.return_value = resp_ok

        with tempfile.TemporaryDirectory() as td, patch.object(image_gen, "backend_config", FAKE_LLM_CFG):
            ref_path = os.path.join(td, "ref.png")
            with open(ref_path, "wb") as f:
                f.write(_png_bytes(80, 80))

            msg, replies = _make_msg(
                json.dumps({"prompt": "加上一顶草帽", "image_urls": [Path(ref_path).as_uri()], "quality": "low"}),
                command="image_gen",
                is_agent=True,
            )
            image_gen.bot_execute(msg, {})

            self.assertEqual(mock_post.call_count, 1)
            called_url = mock_post.call_args.args[0]
            self.assertTrue(called_url.endswith("/v1/images/edits"))
            self.assertEqual(mock_post.call_args.kwargs["data"]["model"], "gpt-image-2.6-sunburst")
            self.assertEqual(msg.payload["mode"], "edit")
            photo_path = replies[0]["photo_url"]
            self.assertTrue(os.path.isfile(photo_path))
            os.unlink(photo_path)

            # Corrupt non-image reference file rejected pre-flight with 400: nemo:
            bad_path = os.path.join(td, "secret.txt")
            with open(bad_path, "wb") as f:
                f.write(b"not an image")
            msg_bad, replies_bad = _make_msg(
                json.dumps({"prompt": "改图", "image_urls": [Path(bad_path).as_uri()]}),
                command="image_gen",
                is_agent=True,
            )
            mock_post.reset_mock()
            image_gen.bot_execute(msg_bad, {})
            self.assertEqual(mock_post.call_count, 0)
            self.assertTrue(replies_bad[0]["text"].startswith("400: nemo: "))

    @patch("plugins.image_gen.requests.post")
    def test_26_parameters_and_complexity_400_fallback(self, mock_post):
        out_b64 = base64.b64encode(_png_bytes(64, 64)).decode("utf-8")
        bad_400 = MagicMock()
        bad_400.status_code = 400
        bad_400.text = "Unknown parameter: 'complexity'"
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {"data": [{"b64_json": out_b64, "size": "1280x720"}]}
        mock_post.side_effect = [bad_400, ok_resp]

        with patch.object(image_gen, "backend_config", FAKE_LLM_CFG):
            msg, replies = _make_msg(
                json.dumps({
                    "prompt": "简洁信息图",
                    "size": "1280x720",
                    "quality": "xhigh",
                    "complexity": "high",
                    "background": "transparent",
                    "output_format": "jpeg",  # transparent coerces jpeg -> png
                }),
                command="image_gen",
                is_agent=True,
            )
            image_gen.bot_execute(msg, {})

        self.assertEqual(mock_post.call_count, 2)
        first_payload = mock_post.call_args_list[0].kwargs["json"]
        second_payload = mock_post.call_args_list[1].kwargs["json"]
        self.assertEqual(first_payload["size"], "1280x720")
        self.assertEqual(first_payload["quality"], "xhigh")
        self.assertEqual(first_payload["complexity"], "high")
        self.assertEqual(first_payload["output_format"], "png")
        self.assertNotIn("complexity", second_payload)
        photo_path = replies[0]["photo_url"]
        self.assertTrue(os.path.isfile(photo_path))
        os.unlink(photo_path)

    def test_builtin_gpt_image_prompting_skill_registered_for_all_users(self):
        from agent.skills import register_skills
        from agent.tool_registry import ToolRegistry

        reg = ToolRegistry()
        register_skills(reg)
        entry = reg.get_tool("skill_gpt_image_prompting")
        self.assertIsNotNone(entry)
        self.assertFalse(entry.requires_superuser)
        res = entry.builtin_executor({}, None)
        self.assertIn("黄金五段式", res["result"])
        self.assertIn("Surgical Edit", res["result"])

    @patch("plugins.image_gen.requests.post")
    def test_fast_mode_403_falls_back_to_26_sunburst_and_no_pruning_constant(self, mock_post):
        self.assertFalse(hasattr(image_gen, "MAX_CACHED_IMAGES"))
        out_b64 = base64.b64encode(_png_bytes(64, 64)).decode("utf-8")
        resp_403 = MagicMock()
        resp_403.status_code = 403
        resp_403.text = "Image generation is not enabled for this group"
        resp_403.raise_for_status.side_effect = requests.HTTPError("403", response=resp_403)
        resp_ok = MagicMock()
        resp_ok.status_code = 200
        resp_ok.json.return_value = {"data": [{"b64_json": out_b64, "size": "1024x1024"}]}
        mock_post.side_effect = [resp_403, resp_ok]

        with patch.object(image_gen, "backend_config", FAKE_LLM_CFG):
            msg, replies = _make_msg("--flare 橘猫")
            image_gen.bot_execute(msg, {})

        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(mock_post.call_args_list[0].kwargs["json"]["model"], "gpt-image-2.6-flare")
        self.assertEqual(mock_post.call_args_list[1].kwargs["json"]["model"], "gpt-image-2.6-sunburst")
        photo_path = replies[0]["photo_url"]
        self.assertTrue(os.path.isfile(photo_path))
        os.unlink(photo_path)


if __name__ == "__main__":
    unittest.main()
