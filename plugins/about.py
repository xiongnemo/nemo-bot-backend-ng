"""
About Plugin
------------
Provides bot system information (migrated from frontend).
"""

import platform
from core.message import Message
from utilities import generic_exception_handler

_name = "关于本 Bot"
_command = ["about"]
_man = "用法: about\n介绍本 Bot 的系统信息。"
_tool_description = "查询当前 Bot 程序的软件版本、Python版本和关于本Bot的基础静态信息（不包含内存/CPU等硬件监控数据）。严禁用于查询实时硬件指标或系统资源！"
_enabled = 1

@generic_exception_handler
def bot_execute(message: Message, config: dict):
    frontend = message.frontend
    frontend_info = getattr(message.context, "frontend_system_info", "")
    if not frontend_info:
        frontend_info = f"nemo-bot-frontend-qq ({frontend}) by nemo, 0.2.0"
        
    # Read avatar info provided dynamically by the specific frontend
    avatar_info = getattr(message.context, "avatar_info", "").strip()
    _legacy_qq_avatar = "头像是卡比，似乎和另外一个 bot 是镜像，但可惜它已经寄了"
    _default_qq_avatar = "头像是《蔚蓝档案》的魔女芹奈（鹫见芹奈，未实装皮肤），换上紫色兜帽的圣三一救护骑士团小天使"

    if not avatar_info or (frontend != "telegram" and avatar_info == _legacy_qq_avatar):
        if frontend == "telegram":
            avatar_info = "头像是《明日方舟》的干员遥（紫野遥 🫧），温柔又勇敢的治愈系偶像少女"
        else:
            avatar_info = _default_qq_avatar

    footnote = """
==
nemo-bot 以使用 Python 而不是 Java, TS, NodeJS, Ruby, Perl, PhP, C+-#%^* 或者 Rust 编写而自豪。
This Nemo has nemo power."""
    text = (
        f"{avatar_info}\n"
        f"==\n"
        f"{frontend_info}\n"
        f"==\n"
        f"nemo-bot-backend-ng by nemo, 0.2.0\n"
        f"由 Python {platform.python_version()} 所执行, \n"
        f"运行在节点 {platform.node()}, \n"
        f"由 {platform.platform()} 所承载。\n"
        f"=="
        f"{footnote}"
    )
    message.reply(text, photo_url="assets/marshmallow.png")
