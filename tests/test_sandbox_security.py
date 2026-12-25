import unittest
import json
import logging
from unittest.mock import MagicMock, patch
from core.recording_message import RecordingMessage
from plugins.python_sandbox import bot_execute
from agent.prompts import build_system_prompt

logger = logging.getLogger(__name__)


class TestSandboxSecurity(unittest.TestCase):
    def test_safe_math_expression(self):
        msg = RecordingMessage({
            "frontend": "onebot",
            "context": {"user_id": "12345", "user_name": "Alice"},
            "request": {"command": "python_sandbox", "args": json.dumps({"code": "x = 10 + 20\nprint(x)"})}
        })
        bot_execute(msg, {})
        self.assertIsNotNone(msg.payload)
        self.assertEqual(msg.payload.get("stdout"), "30")

    def test_blocked_system_imports(self):
        dangerous_codes = [
            "import ctypes\nctypes.windll.kernel32.GlobalMemoryStatusEx()",
            "import psutil\nprint(psutil.virtual_memory())",
            "__import__('os').system('dir')",
            "import subprocess\nsubprocess.run(['dir'])",
            "import socket\nsocket.gethostname()",
            "os.system('whoami')",
            "sys.exit(0)",
        ]
        for code in dangerous_codes:
            with self.subTest(code=code):
                msg = RecordingMessage({
                    "frontend": "onebot",
                    "context": {"user_id": "12345", "user_name": "Alice"},
                    "request": {"command": "python_sandbox", "args": json.dumps({"code": code})}
                })
                bot_execute(msg, {})
                self.assertIsNotNone(msg.payload)
                self.assertIn("安全拦截", msg.payload.get("error", ""))

    def test_prompt_system_status_restriction_for_non_admin(self):
        msg = RecordingMessage({
            "frontend": "onebot",
            "context": {"user_id": "999999", "user_name": "RegularUser"},
            "request": {"command": "agent", "args": "看看电脑内存占用量？"}
        })
        mock_store = MagicMock()
        mock_store.get.return_value = []
        mock_store.list_all.return_value = {}
        prompt = build_system_prompt(msg, state_store=mock_store, tools=[])
        self.assertIn("严禁查询宿主机硬件与系统状态", prompt)
        self.assertIn("严禁执行系统级运维与探测代码", prompt)
        self.assertIn("必须直接用对应人格方式拒绝", prompt)

    @patch("agent.prompts.get_superusers")
    def test_prompt_superuser_has_superuser_status(self, mock_su):
        mock_su.return_value = ["1527445228"]
        msg = RecordingMessage({
            "frontend": "onebot",
            "context": {"user_id": "1527445228", "user_name": "Admin"},
            "request": {"command": "agent", "args": "查看系统状态"}
        })
        mock_store = MagicMock()
        mock_store.get.return_value = []
        mock_store.list_all.return_value = {}
        prompt = build_system_prompt(msg, state_store=mock_store, tools=[])
        self.assertIn("超级管理员 (Superuser)", prompt)
        self.assertNotIn("系统检测到当前交互用户不是管理员（普通用户）", prompt)


if __name__ == "__main__":
    unittest.main()
