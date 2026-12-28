import base64
import gzip
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image

from agent.vision_tagger import (
    UnsupportedMediaError,
    _prepare_image,
    async_tag_images,
    prepare_media_for_vision,
)
from core.message import Message
from nemollm.types import LLMResponse
from plugins import vision_analyze


def _make_pattern_bytes(width: int, height: int, fmt: str = "PNG", mode: str = "RGB", seed: int = 0) -> bytes:
    img = Image.new(mode, (width, height))
    px = img.load()
    for y in range(height):
        for x in range(width):
            r = (x * 7 + y * 3 + seed * 31) % 256
            g = (x * 2 + y * 11 + seed * 17) % 256
            b = ((x ^ y) * 5 + seed * 13) % 256
            if mode == "RGBA":
                px[x, y] = (r, g, b, 128 if (x + y) % 2 == 0 else 255)
            else:
                px[x, y] = (r, g, b)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_animated_gif_with_black_intro() -> bytes:
    black = Image.new("RGB", (120, 90), (0, 0, 0))
    frame1 = Image.open(io.BytesIO(_make_pattern_bytes(120, 90, fmt="PNG", seed=5)))
    buf = io.BytesIO()
    black.save(buf, format="GIF", save_all=True, append_images=[frame1], duration=100, loop=0)
    return buf.getvalue()


def _make_synthetic_mp4_file(path: str, width: int = 160, height: int = 120) -> None:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise unittest.SkipTest("ffmpeg not installed")
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration=0.6:size={width}x{height}:rate=10",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        path,
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to generate synthetic mp4: {proc.stderr.decode(errors='ignore')}")


class TestVisionMediaNormalization(unittest.TestCase):
    def test_rgba_png_and_animated_gif_normalized_to_verified_jpeg(self):
        rgba_bytes = _make_pattern_bytes(1600, 900, fmt="PNG", mode="RGBA")
        b64_jpeg, sha_hex, dhash_hex, detail = _prepare_image(rgba_bytes, max_dim=1024)
        self.assertEqual(len(sha_hex), 64)
        self.assertEqual(len(dhash_hex), 16)
        self.assertEqual(detail, "auto")
        decoded = base64.b64decode(b64_jpeg)
        self.assertTrue(decoded.startswith(b"\xff\xd8"))
        with Image.open(io.BytesIO(decoded)) as out:
            self.assertEqual(out.format, "JPEG")
            self.assertEqual(out.mode, "RGB")
            self.assertLessEqual(max(out.width, out.height), 1024)

        gif_bytes = _make_animated_gif_with_black_intro()
        b64_gif, _, dhash_gif, detail_gif = _prepare_image(gif_bytes, max_dim=1024)
        self.assertEqual(detail_gif, "low")
        self.assertNotIn(dhash_gif, ("0000000000000000", "ffffffffffffffff"))
        with Image.open(io.BytesIO(base64.b64decode(b64_gif))) as out_gif:
            self.assertEqual(out_gif.format, "JPEG")

    def test_non_visual_and_corrupt_payloads_rejected_preflight(self):
        bad_payloads = [
            (b"", "empty.jpg"),
            (b"<!DOCTYPE html><html><body>403 Forbidden</body></html>", "http://example.com/img"),
            (b'{"code": 403, "msg": "rkey expired"}', "http://multimedia.nt.qq.com.cn/download"),
            (gzip.compress(b'{"v":"5.5.2","fr":60}'), "sticker.tgs"),
            (b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n", "report.pdf"),
            (b"PK\x03\x04\x14\x00\x00\x00dummyzip", "archive.apk"),
            (b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00M4A ", "voice.m4a"),
            (b"\x89PNG\r\n\x1a\nTRUNCATED_GARBAGE", "broken.png"),
            (os.urandom(256), "random.bin"),
        ]
        for payload, hint in bad_payloads:
            with self.subTest(hint=hint):
                with self.assertRaises(UnsupportedMediaError):
                    _prepare_image(payload, url_hint=hint)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_mp4_keyframe_extraction_local_and_bytes_mode(self):
        with tempfile.TemporaryDirectory() as td:
            mp4_path = os.path.join(td, "sample.mp4")
            _make_synthetic_mp4_file(mp4_path, width=320, height=180)
            with open(mp4_path, "rb") as f:
                raw_mp4 = f.read()

            # 1. Local file path mode (direct ffmpeg -i <path>)
            b64_1, sha_1, dhash_1, detail_1 = _prepare_image(
                raw_mp4, url_hint=Path(mp4_path).as_uri(), local_path=mp4_path
            )
            self.assertEqual(detail_1, "auto")
            self.assertEqual(len(sha_1), 64)
            self.assertEqual(len(dhash_1), 16)
            with Image.open(io.BytesIO(base64.b64decode(b64_1))) as im1:
                self.assertEqual(im1.format, "JPEG")
                self.assertEqual(im1.size, (320, 180))

            # 2. Remote bytes mode (temp file fallback)
            b64_2, sha_2, dhash_2, detail_2 = _prepare_image(
                raw_mp4, url_hint="https://example.com/clip.mp4", local_path=None
            )
            self.assertEqual(sha_1, sha_2)
            self.assertEqual(dhash_1, dhash_2)
            self.assertEqual(detail_1, detail_2)
            with Image.open(io.BytesIO(base64.b64decode(b64_2))) as im2:
                self.assertEqual(im2.format, "JPEG")

    @patch("agent.vision_tagger._fetch_image_bytes")
    @patch("agent.vision_tagger.get_registry")
    @patch("agent.vision_tagger.backend_config", {"llm": {"vision_model": ["p:gpt-5.4-mini", "g:gemini"]}})
    def test_async_tag_images_never_calls_llm_on_invalid_media_and_dedups_urls(self, mock_get_reg, mock_fetch):
        mem_kv: dict[tuple[str, str, str], str] = {}
        store = MagicMock()
        store.get.side_effect = lambda ns, sc, k, default=None: mem_kv.get((ns, sc, k), default)
        store.set.side_effect = lambda ns, sc, k, v: mem_kv.__setitem__((ns, sc, k), v)

        fake_oai = MagicMock()
        fake_oai.chat.return_value = LLMResponse(text="有效图片内容")
        fake_gem = MagicMock()
        fake_reg = MagicMock()
        fake_reg.providers = {"p": fake_oai, "g": fake_gem}
        mock_get_reg.return_value = fake_reg

        # Case 1: HTML error page -> 0 calls to either provider
        mock_fetch.return_value = b"<html><body>expired</body></html>"
        async_tag_images(["http://qq.example/expired"], "m_html", store)
        self.assertEqual(fake_oai.chat.call_count, 0)
        self.assertEqual(fake_gem.chat.call_count, 0)

        # Case 2: Duplicate URLs [valid, valid, invalid.tgs] -> only 1 single-image call, NO summary call
        valid_png = _make_pattern_bytes(400, 300, fmt="PNG", seed=1)
        payloads = {
            "file:///tmp/valid.png": valid_png,
            "file:///tmp/broken.tgs": gzip.compress(b'{"lottie":1}'),
        }
        mock_fetch.side_effect = lambda u: payloads[u]
        async_tag_images(
            ["file:///tmp/valid.png", "file:///tmp/valid.png", "file:///tmp/broken.tgs"],
            "m_dup",
            store,
        )
        self.assertEqual(fake_oai.chat.call_count, 1)
        self.assertNotIn(("img_tags", "summary", "m_dup"), mem_kv)

        # Case 3: Two distinct valid images -> tags 2nd image + calls multi-image summary
        valid_png_2 = _make_pattern_bytes(420, 310, fmt="PNG", seed=9)
        payloads["file:///tmp/valid2.png"] = valid_png_2
        async_tag_images(["file:///tmp/valid.png", "file:///tmp/valid2.png"], "m_two", store)
        # +1 for valid2 single tag, +1 for summary of (valid, valid2)
        self.assertEqual(fake_oai.chat.call_count, 3)
        self.assertIn(("img_tags", "summary", "m_two"), mem_kv)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    @patch("plugins.vision_analyze.get_registry")
    @patch("plugins.vision_analyze.backend_config", {"llm": {"vision_model": ["p:gpt-5.4-mini"]}})
    def test_vision_analyze_plugin_rejects_invalid_and_accepts_mp4(self, mock_get_reg):
        fake_client = MagicMock()
        fake_client.chat.return_value = LLMResponse(text="这是一段测试动画画面")
        fake_reg = MagicMock()
        fake_reg.providers = {"p": fake_client}
        mock_get_reg.return_value = fake_reg

        def _make_msg(args: str):
            msg = Message({
                "frontend": "test",
                "context": {"user_id": "1", "group_id": "2", "message_id": "m1"},
                "request": {"command": "vision_analyze", "args": args},
            })
            replies: list[str] = []
            msg.reply = lambda text="", **kw: replies.append(text)
            return msg, replies

        with tempfile.TemporaryDirectory() as td:
            # 1. Invalid HTML file -> 400: nemo: ... and 0 LLM calls
            bad_path = os.path.join(td, "error.html")
            with open(bad_path, "wb") as f:
                f.write(b"<!DOCTYPE html><html>not an image</html>")

            msg_bad, replies_bad = _make_msg(f"{Path(bad_path).as_uri()} 看图")
            vision_analyze.bot_execute(msg_bad, {})
            self.assertEqual(fake_client.chat.call_count, 0)
            self.assertTrue(any(r.startswith("400: nemo: ") for r in replies_bad), replies_bad)

            # 2. Valid MP4 -> extracts keyframe and sends verified data:image/jpeg URI to LLM
            mp4_path = os.path.join(td, "anim.mp4")
            _make_synthetic_mp4_file(mp4_path, width=200, height=150)
            msg_ok, replies_ok = _make_msg(f"{Path(mp4_path).as_uri()} 看看这是什么")
            vision_analyze.bot_execute(msg_ok, {})
            self.assertEqual(fake_client.chat.call_count, 1)
            sent_msg = fake_client.chat.call_args.kwargs["messages"][0]
            img_url = sent_msg.content[1]["image_url"]["url"]
            self.assertTrue(img_url.startswith("data:image/jpeg;base64,"))
            jpeg_bytes = base64.b64decode(img_url.split(",", 1)[1])
            self.assertTrue(jpeg_bytes.startswith(b"\xff\xd8"))
            self.assertEqual(msg_ok.payload["analysis"], "这是一段测试动画画面")
            self.assertIn("这是一段测试动画画面", replies_ok)

    def test_telegram_frontend_animation_does_not_duplicate_imgs(self):
        import importlib.util

        tg_app_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "nemo-bot-frontend-telegram",
            "app.py",
        )
        if not os.path.isfile(tg_app_path):
            self.skipTest("Telegram frontend not present")

        spec = importlib.util.spec_from_file_location("tg_frontend_app_test", tg_app_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        fe = mod.TelegramFrontend.__new__(mod.TelegramFrontend)
        fe.resolve_media_file = lambda fid, fuid="": f"file:///cache/{fuid or fid}.{'jpg' if 'thumb' in fid else 'mp4'}"

        # Realistic Telegram GIF payload: Telegram populates BOTH `animation` AND legacy `document`
        tg_msg = {
            "animation": {
                "file_id": "anim_fid_1",
                "file_unique_id": "AgAD_TEST",
                "file_name": "funny.mp4",
                "mime_type": "video/mp4",
                "thumbnail": {"file_id": "thumb_fid_1", "file_unique_id": "AQAD_THUMB"},
            },
            "document": {
                "file_id": "anim_fid_1",
                "file_unique_id": "AgAD_TEST",
                "file_name": "funny.mp4",
                "mime_type": "video/mp4",
                "thumbnail": {"file_id": "thumb_fid_1", "file_unique_id": "AQAD_THUMB"},
            },
        }
        imgs, files, fallback_text, media_type = fe._extract_media(tg_msg)
        self.assertEqual(imgs, ["file:///cache/AgAD_TEST.mp4"])
        self.assertEqual(files, [])
        self.assertEqual(media_type, "GIF/Animation")
        self.assertIn("动图", fallback_text)


if __name__ == "__main__":
    unittest.main()
