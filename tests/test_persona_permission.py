import unittest
from unittest.mock import patch, MagicMock

from core.message import Message
from runtime import context
import plugins.sys_persona as sys_persona


def _msg(user_id: str, args: str) -> Message:
    m = Message({
        "frontend": "onebot",
        "context": {"group_id": "1001", "user_id": user_id},
        "request": {"command": "persona", "args": args},
    })
    m.reply = MagicMock()
    return m


def _run(user_id: str, args: str):
    """Execute plugin and return the text it replied with."""
    m = _msg(user_id, args)
    sys_persona.bot_execute(m, {})
    return m.reply.call_args[0][0] if m.reply.call_args else None


class TestPersonaPermission(unittest.TestCase):
    def setUp(self):
        self._old_ps = getattr(context, "persona_store", None)
        self._old_ss = getattr(context, "state_store", None)
        self.ps = MagicMock()
        self.ps.set_active_persona.return_value = (True, "已切换")
        self.ps.reset_active_persona.return_value = (True, "已重置")
        self.ps.set_global_default_persona.return_value = (True, "已设置全局")
        self.ps.reload.return_value = 8
        active = MagicMock(id="nemo", display_name="Nemo", description="d", is_default=True)
        self.ps.get_active_persona.return_value = active
        self.ps.list_personas.return_value = [active]
        context.persona_store = self.ps
        context.state_store = MagicMock()

    def tearDown(self):
        context.persona_store = self._old_ps
        context.state_store = self._old_ss

    @patch("config.is_superuser", return_value=False)
    def test_non_superuser_denied_for_write_actions(self, _):
        for args in ("switch maid", "maid", "reset", "reload", "global maid",
                     '{"action": "switch", "persona_id": "maid"}'):
            res = _run("999", args)
            self.assertTrue(str(res).startswith("401: nemo:"), f"args={args!r} -> {res!r}")
        self.ps.set_active_persona.assert_not_called()
        self.ps.reset_active_persona.assert_not_called()
        self.ps.reload.assert_not_called()
        self.ps.set_global_default_persona.assert_not_called()

    @patch("config.is_superuser", return_value=False)
    def test_non_superuser_can_list(self, _):
        res = _run("999", "list")
        self.assertIn("系统可用角色列表", res)

    @patch("config.is_superuser", return_value=True)
    def test_superuser_allowed(self, _):
        self.assertIn("已切换", _run("1", "switch maid"))
        self.ps.set_active_persona.assert_called_once()
        self.assertIn("8", _run("1", "reload"))
        self.assertIn("已设置全局", _run("1", "global maid"))


if __name__ == "__main__":
    unittest.main()
