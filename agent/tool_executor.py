"""
ToolExecutor — routes tool calls to either the process pool (for plugins)
or runs them locally (for builtins).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from core.message import Message
from runtime.executor import Executor
from runtime.sender import Sender
from store.state_store import StateStore
from .tool_registry import ToolRegistry

logger = logging.getLogger(__name__)

# Hard output truncation limits (chars) to prevent single bulky tool responses
# (such as parallel `webfetch` calls on raw web pages) from blowing up daily token quotas.
DEFAULT_MAX_TOOL_OUTPUT_CHARS = 4500
TOOL_OUTPUT_LIMIT_OVERRIDES: dict[str, int] = {
    "read_document": 24000,
    "tool_search": 12000,
}
_PRESERVED_INTERNAL_KEYS = frozenset({"_raw_actions", "_loaded_tool_names"})


def _truncate_str(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit < 200:
        return text[:limit] + "…"
    head = int(limit * 0.8)
    tail = max(0, limit - head - 60)
    omitted = len(text) - head - tail
    if tail > 0:
        return f"{text[:head]}\n\n... [输出过长，已省略中间 {omitted} 字符以节约上下文] ...\n\n{text[-tail:]}"
    return f"{text[:head]}\n... [输出过长，已省略后续 {omitted} 字符以节约上下文]"


def _truncate_tool_output(tool_name: str, obs: dict[str, Any], max_chars: int | None = None) -> dict[str, Any]:
    """Clamp bulky string/payload fields in a tool observation without touching internal metadata."""
    if not isinstance(obs, dict):
        return obs

    if max_chars is None:
        if tool_name.startswith("skill_"):
            max_chars = 12000
        else:
            max_chars = TOOL_OUTPUT_LIMIT_OVERRIDES.get(tool_name, DEFAULT_MAX_TOOL_OUTPUT_CHARS)

    # Check serialized size excluding internal keys
    public_view = {k: v for k, v in obs.items() if k not in _PRESERVED_INTERNAL_KEYS}
    try:
        serialized_len = len(json.dumps(public_view, ensure_ascii=False, default=str))
    except Exception:
        serialized_len = 0
    if serialized_len <= max_chars:
        return obs

    out = dict(obs)

    # If both `text` and rich `payload` exist (e.g. legacy plugin like webfetch duplicating content),
    # avoid paying twice by keeping `text` concise when `payload` carries the main data.
    payload = out.get("payload")
    if payload is not None and isinstance(out.get("text"), str):
        try:
            payload_len = len(json.dumps(payload, ensure_ascii=False, default=str))
        except Exception:
            payload_len = 0
        if payload_len > 1000 and len(out["text"]) > 400:
            out["text"] = _truncate_str(out["text"], 400)

    # Truncate primary string fields
    for key in ("result", "content", "text", "stdout"):
        val = out.get(key)
        if isinstance(val, str) and len(val) > max_chars:
            out[key] = _truncate_str(val, max_chars)

    # Truncate bulky payload (dict string fields or serialized fallback)
    if out.get("payload") is not None:
        p = out["payload"]
        if isinstance(p, str) and len(p) > max_chars:
            out["payload"] = _truncate_str(p, max_chars)
        elif isinstance(p, dict):
            p_copy = dict(p)
            per_field_cap = max(800, max_chars - 500)
            for pk, pv in p_copy.items():
                if isinstance(pv, str) and len(pv) > per_field_cap:
                    p_copy[pk] = _truncate_str(pv, per_field_cap)
            try:
                if len(json.dumps(p_copy, ensure_ascii=False, default=str)) > max_chars:
                    raw_p = json.dumps(p_copy, ensure_ascii=False, default=str)
                    out["payload"] = _truncate_str(raw_p, max_chars)
                else:
                    out["payload"] = p_copy
            except Exception:
                out["payload"] = p_copy
        else:
            try:
                raw_p = json.dumps(p, ensure_ascii=False, default=str)
                if len(raw_p) > max_chars:
                    out["payload"] = _truncate_str(raw_p, max_chars)
            except Exception:
                pass

    logger.info(
        "Truncated bulky output for tool %s (%d -> <=%d chars)",
        tool_name, serialized_len, max_chars,
    )
    return out


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, executor: Executor, state_store: StateStore, sender: Sender, scheduler=None):
        self.registry = registry
        self.executor = executor
        self.state_store = state_store
        self.sender = sender
        self.scheduler = scheduler

    def execute(self, tool_name: str, arguments: dict, message: Message) -> dict[str, Any]:
        """
        Execute a tool and return an observation dict for the LLM.
        """
        entry = self.registry.get_tool(tool_name)
        if not entry:
            return {"error": f"Unknown tool: {tool_name}"}

        # Permission check happens here too, just in case
        if entry.requires_superuser:
            from config import is_superuser
            if not is_superuser(message.frontend, message.context.user_id):
                logger.warning(
                    "User %s attempted to use superuser tool %s",
                    message.context.user_id, tool_name
                )
                return {"error": "Permission denied: superuser only"}

        logger.info("Executing tool: %s with args: %s", tool_name, arguments)

        if entry.is_plugin:
            obs = self._execute_plugin(entry.plugin_name, arguments, message, entry)
        else:
            obs = self._execute_builtin(entry, arguments, message)
        return _truncate_tool_output(tool_name, obs)

    def _execute_builtin(self, entry, arguments: dict, message: Message) -> dict:
        try:
            result = entry.builtin_executor(arguments, message, self.sender)
            import json
            res_str = json.dumps(result, ensure_ascii=False)
            logger.info("Tool %s succeeded with result: %s", entry.definition.name, res_str[:200] + ("..." if len(res_str) > 200 else ""))
            return result
        except Exception as e:
            logger.exception("Builtin tool %s failed", entry.definition.name)
            return {"error": str(e)}

    def _execute_plugin(self, plugin_name: str, arguments: dict, message: Message, entry: ToolEntry) -> dict:
        import json
        
        # Check if this is a modern plugin with custom parameters or a legacy one
        props = entry.definition.parameters.get("properties", {})
        if list(props.keys()) == ["query"]:
            # Legacy: pass just the query string
            query_str = str(arguments.get("query", ""))
        else:
            # Modern: pass the full arguments dict as a JSON string
            query_str = json.dumps(arguments, ensure_ascii=False)
        
        # Prepare the message dict
        msg_dict = message.to_dict()
        msg_dict["request"]["args"] = query_str
        msg_dict["request"]["command"] = plugin_name
        msg_dict["request"]["is_agent"] = True
        
        config = self.state_store.get_plugin_config(plugin_name)
        
        from config import backend_config
        plugin_timeout = float(backend_config.get("llm", {}).get("timeout", 120.0))
        
        # Sync call to the process pool
        result = self.executor.run_plugin_sync(
            message_dict=msg_dict,
            plugin_name=plugin_name,
            plugin_config=config,
            timeout=plugin_timeout,
        )
        
        if result.get("ok"):
            # Update config if the plugin mutated it
            new_config = result.get("config")
            if new_config and new_config != config:
                self.state_store.set_plugin_config(plugin_name, new_config)
                
            # Extract text output
            actions = result.get("actions", [])
            text_output = "\n".join(a.get("text", "") for a in actions if a.get("text"))
            
            photo_urls = [a.get("photo_url") for a in actions if a.get("photo_url")]
            voice_urls = [a.get("voice_url") for a in actions if a.get("voice_url")]
            
            obs = {
                "text": text_output or "(插件无文本输出)",
                "payload": result.get("payload"),
                "ok": True,
            }
            if photo_urls: obs["photo_urls"] = photo_urls
            if voice_urls: obs["voice_urls"] = voice_urls
            
            # Pack raw actions so the runner can forward them to the user
            obs["_raw_actions"] = actions
            logger.info(f"Tool {plugin_name} succeeded with result: {obs['text']}")
            return obs
        else:
            logger.warning(f"Tool {plugin_name} failed: {result.get('error')}")
            return {
                "ok": False,
                "error": result.get("error", "Unknown error in plugin"),
            }
