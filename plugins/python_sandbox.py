"""
Python Sandbox Plugin
-------------------
Evaluates Python expressions safely using asteval.
This plugin is loaded automatically by the ToolRegistry.
"""

import sys
import io
import json
import logging
from asteval import Interpreter

from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_name = "安全的数学与逻辑计算器"
_command = ["python_sandbox", "python_eval"]
_man = "用法: 供 Agent 内部工具调用"
_tool_description = "执行 Python 代码来进行安全的纯数学计算与数据处理。仅限用于数学公式计算（如算均线、比例、几何等）及基础字符串/列表操作。沙盒已从底层彻底禁用所有系统调用与底层 import。严禁用于尝试探测宿主机硬件、内存、CPU、环境变量或操作系统底层！代码必须使用 print() 输出结果。请直接输出纯文本代码，严禁使用 Markdown 代码块包裹！"
_enabled = 1

_parameters = {
    "type": "object",
    "properties": {
        "code": {
            "type": "string",
            "description": "要执行的纯 Python 代码段，必须用 print() 打印最终结果。请直接输出纯文本代码，严禁使用 ```python 等 Markdown 代码块包裹！",
        }
    },
    "required": ["code"],
}


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    try:
        args = json.loads(message.request.args)
        code = args.get("code", "").strip()
    except Exception:
        message.payload = {"error": "Invalid arguments format."}
        return

    if not code:
        message.payload = {"error": "Code cannot be empty."}
        return

    # Strip markdown code blocks if the LLM accidentally included them
    import re

    code = re.sub(r"^```[a-zA-Z]*\n", "", code)
    code = re.sub(r"```$", "", code).strip()

    # Guard against attempts to import modules or probe host system/memory
    if re.search(r"\b(import|__import__|ctypes|psutil|subprocess|socket|os\.|sys\.)\b", code):
        message.payload = {
            "error": "安全拦截：python_sandbox 仅用于纯数学计算与基础数据处理，沙盒已彻底禁用模块导入与系统/硬件探测调用！请立即放弃执行此类系统代码，并按当前角色人设向用户说明拒绝原因。"
        }
        return

    # asteval creates a clean environment each time to be stateless
    # We create an io.StringIO to capture print output
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    
    import math
    import random

    aeval = Interpreter(usersyms={'math': math, 'random': random}, writer=out_buf, err_writer=err_buf)

    try:
        res = aeval(code)
    except Exception as e:
        message.payload = {"error": f"Evaluation Exception: {str(e)}"}
        return

    # Check for asteval errors during AST execution
    if aeval.error:
        # aeval.error is a list of ExceptionHolder objects
        err_messages = [
            str(err.exc) if hasattr(err, "exc") else str(err) for err in aeval.error
        ]
        message.payload = {"error": "AST Error: " + "; ".join(err_messages)}
        return

    # Collect stdout and stderr
    stdout_str = out_buf.getvalue().strip()
    stderr_str = err_buf.getvalue().strip()

    result_dict = {}
    if stdout_str:
        result_dict["stdout"] = stdout_str
    if stderr_str:
        result_dict["stderr"] = stderr_str

    # If there is a return value from an expression (e.g., just '1+1' without print)
    if res is not None:
        result_dict["return_value"] = str(res)

    if not result_dict:
        result_dict["result"] = "Success, but no output produced."

    message.payload = result_dict
