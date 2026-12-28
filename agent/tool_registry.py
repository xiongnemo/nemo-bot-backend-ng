"""
ToolRegistry — manages available tools for the Agent.

Combines standard plugin adapters, builtin tools (chat history),
and superuser tools (shell, config).
Enforces permissions so only superusers see/use dangerous tools.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, List

from core.message import Message
from nemollm.types import ToolDefinition

from config import is_superuser

logger = logging.getLogger(__name__)


@dataclass
class ToolEntry:
    definition: ToolDefinition
    is_plugin: bool = False
    plugin_name: str | None = None
    builtin_executor: Callable | None = None
    requires_superuser: bool = False


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolEntry] = {}

    def register_plugin(self, name: str, description: str, requires_superuser: bool = False, parameters: dict | None = None):
        """Register a legacy plugin as an LLM tool."""
        if parameters is None:
            # By default, plugins take a single string argument "query"
            parameters = {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "查询内容或指令参数"},
                },
                "required": ["query"],
            }
        
        defn = ToolDefinition(
            name=name,
            description=description,
            parameters=parameters,
        )
        self._tools[name] = ToolEntry(
            definition=defn,
            is_plugin=True,
            plugin_name=name,
            requires_superuser=requires_superuser,
        )

    def register_builtin(self, defn: ToolDefinition, executor: Callable, requires_superuser: bool = False):
        """Register a native Python function as a tool."""
        self._tools[defn.name] = ToolEntry(
            definition=defn,
            is_plugin=False,
            builtin_executor=executor,
            requires_superuser=requires_superuser,
        )

    def get_tool(self, name: str) -> ToolEntry | None:
        return self._tools.get(name)

    def get_tools_for_user(self, frontend: str, user_id: str) -> List[ToolDefinition]:
        """Return only the tools this user is allowed to see (sorted deterministically for KV cache stability)."""
        su = is_superuser(frontend, user_id)
        return sorted(
            [
                entry.definition
                for entry in self._tools.values()
                if not entry.requires_superuser or su
            ],
            key=lambda d: d.name,
        )

    def load_defaults(self):
        """Auto-discover plugins from the plugins/ directory and register them.

        Each plugin module can declare the following top-level attributes:
          _name            (str)  — Human-readable name (required for discovery)
          _man             (str)  — Human-readable manual / usage (for command mode)
          _tool_description (str) — LLM-optimized description (preferred for agent mode)
          _command         (list) — Command trigger words (for command mode)

        If _tool_description is absent, we synthesize one from _name + _man.
        Plugins without _name are skipped (not agent-compatible).
        """
        import re
        from plugins import get_loaded_plugins

        count = 0
        loaded_plugins = get_loaded_plugins()
        for module_name, mod in loaded_plugins.items():
            # Skip modules that don't declare _name (not a proper plugin)
            if not hasattr(mod, "_name"):
                logger.debug("Skipping %s: no _name attribute", module_name)
                continue

            # Skip disabled plugins
            if not getattr(mod, "_enabled", True):
                logger.info("Skipping tool registration for disabled plugin %s (_enabled is falsey)", module_name)
                continue

            # Skip plugins explicitly hidden from agent / not registered as tools
            if getattr(mod, "_hide_from_agent", False) or getattr(mod, "_as_tool", True) is False:
                logger.info("Skipping tool registration for %s (_hide_from_agent=True)", module_name)
                continue

            # Determine the description for the LLM
            if hasattr(mod, "_tool_description"):
                description = mod._tool_description
            else:
                # Synthesize from _name + _man, stripping {0} placeholders
                description = getattr(mod, "_name", module_name)
                man = getattr(mod, "_man", "")
                if man:
                    # Remove {0} placeholder and extra whitespace
                    clean_man = re.sub(r"\{0\}\s*", "", man).strip()
                    description = f"{description}。{clean_man}"

            parameters = getattr(mod, "_parameters", None)
            requires_superuser = getattr(mod, "_superuser_only", False)
            self.register_plugin(module_name, description, parameters=parameters, requires_superuser=requires_superuser)
            count += 1

        logger.info("Auto-discovered and registered %d plugin tools", count)

    def reload_plugins(self) -> int:
        """Re-discover and update plugin tools without removing built-in or superuser tools."""
        from plugins import get_loaded_plugins
        get_loaded_plugins(reload=True)

        # Retain only non-plugin tools (built-in and superuser tools)
        self._tools = {k: v for k, v in self._tools.items() if not v.is_plugin}
        self.load_defaults()
        plugin_count = len([v for v in self._tools.values() if v.is_plugin])
        logger.info("ToolRegistry reloaded: %d plugin tools registered", plugin_count)
        return plugin_count

