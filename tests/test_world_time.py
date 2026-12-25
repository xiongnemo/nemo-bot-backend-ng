import unittest
from types import SimpleNamespace

from plugins import world_time as wt


class TestWorldTimePlugin(unittest.TestCase):
    def test_default_world_time_output(self):
        out = wt.world_time("")
        for expected in [
            "此运行时时间:",
            "中国标准时间:",
            "太平洋时间（伯克利、西雅图、森尼韦尔）:",
            "中部时间（芝加哥、圣路易斯）:",
            "东部时间（纽约、波士顿、剑桥、多伦多）:",
            "欧洲中部时间（丹麦、瑞士）:",
            "日本标准时间:",
            "澳大利亚东部时间（悉尼、墨尔本）:",
        ]:
            self.assertIn(expected, out)

    def test_specific_and_case_insensitive_timezone(self):
        out_exact = wt.world_time("America/New_York")
        self.assertIn("此运行时时间:", out_exact)
        self.assertIn("America/New_York:", out_exact)

        out_lower = wt.world_time("utc")
        self.assertIn("UTC:", out_lower)
        self.assertIn("(+0000)", out_lower)

    def test_unknown_timezone_returns_404_error(self):
        out = wt.world_time("Mars/Olympus")
        self.assertTrue(out.startswith("404: nemo: "), f"Unexpected error format: {out!r}")

    def test_bot_execute_replies(self):
        replies = []
        msg = SimpleNamespace(
            request=SimpleNamespace(args="Asia/Tokyo"),
            reply=lambda text, **kw: replies.append(text),
        )
        wt.bot_execute(msg, {})
        self.assertEqual(len(replies), 1)
        self.assertIn("Asia/Tokyo:", replies[0])


if __name__ == "__main__":
    unittest.main()
