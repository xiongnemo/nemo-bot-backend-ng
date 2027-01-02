"""
ToolRegistry — manages available tools for the Agent.

Combines standard plugin adapters, builtin tools (chat history),
and superuser tools (shell, config).
Enforces permissions so only superusers see/use dangerous tools.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Callable, List

from core.message import Message
from nemollm.types import ToolDefinition

from config import is_superuser

logger = logging.getLogger(__name__)

# High-frequency core tools eagerly sent on Step 1.
# Deliberately contains ONLY non-superuser tools so normal users and superusers
# share the exact same initial `tools` prefix for maximum KV-cache hit rate.
CORE_TOOL_NAMES: frozenset[str] = frozenset({
    "tool_search",
    "think",
    "search_chat_history",
    "get_recent_messages",
    "oaisearch",
    "antsearch",
    "search_feeds",
    "webfetch",
    "vision_analyze",
    "send_message",
    "adjust_affinity",
    "remember_fact",
    "python_sandbox",
    "paper_trade",
    "ticker",
    "crypto_trend",
    "tradingview",
})

# Deterministic category display order for compact deferred-tool catalog in static system prompt
_DEFERRED_CATEGORY_ORDER: tuple[str, ...] = (
    "生图与渲染",
    "股票与链上行情",
    "汇率/天气/出行",
    "好感/记忆/画像",
    "资讯订阅与频道",
    "定时任务与子代理",
    "实用工具与群管",
    "技能手册",
    "其他扩展",
    "管理员专用[仅超管]",
)

# tool_name -> (category, compact Chinese label)
_DEFERRED_TOOL_META: dict[str, tuple[str, str]] = {
    # 生图与渲染
    "image_gen": ("生图与渲染", "AI生图改图"),
    "skill_gpt_image_prompting": ("生图与渲染", "生图提示词手册"),
    "md_render": ("生图与渲染", "Markdown转图"),
    # 股票与链上行情
    "sina_stock": ("股票与链上行情", "A股港美股"),
    "yahoo_stock": ("股票与链上行情", "全球股票"),
    "heatmap": ("股票与链上行情", "市场热力图"),
    "liq_heatmap": ("股票与链上行情", "合约爆仓清算热力图"),
    "onchain_dex": ("股票与链上行情", "链上DEX币"),
    "polymarket": ("股票与链上行情", "预测市场"),
    "usdt_price": ("股票与链上行情", "USDT场外价"),
    # 汇率/天气/出行
    "currencies": ("汇率/天气/出行", "外汇汇率"),
    "rmbfx": ("汇率/天气/出行", "银行结售汇比价"),
    "unionpay_card_fx": ("汇率/天气/出行", "银联汇率"),
    "icbc_exchange": ("汇率/天气/出行", "工行牌价"),
    "weather": ("汇率/天气/出行", "城市天气"),
    "cma_pictures": ("汇率/天气/出行", "气象云图雷达"),
    "flight_tracker": ("汇率/天气/出行", "航班查询"),
    "world_time": ("汇率/天气/出行", "世界时间"),
    # 好感/记忆/画像
    "query_affinity": ("好感/记忆/画像", "查好感"),
    "query_affinity_history": ("好感/记忆/画像", "好感历史"),
    "gift_affinity": ("好感/记忆/画像", "赠好感"),
    "affinity": ("好感/记忆/画像", "好感卡片"),
    "affinity_rank": ("好感/记忆/画像", "好感排行"),
    "update_profile": ("好感/记忆/画像", "更新画像"),
    "forget_fact": ("好感/记忆/画像", "遗忘记忆"),
    "core_memory": ("好感/记忆/画像", "记忆管理"),
    # 资讯订阅与频道
    "get_feed_by_id": ("资讯订阅与频道", "资讯全文"),
    "list_channels": ("资讯订阅与频道", "频道列表"),
    "list_my_subscriptions": ("资讯订阅与频道", "我的订阅"),
    "subscribe_channel": ("资讯订阅与频道", "订阅频道"),
    "unsubscribe_channel": ("资讯订阅与频道", "退订频道"),
    "set_subscription_blacklist": ("资讯订阅与频道", "订阅黑名单"),
    "set_channel_gatekeeper": ("资讯订阅与频道", "频道审核开关"),
    "add_channel": ("资讯订阅与频道", "新增频道"),
    "update_channel": ("资讯订阅与频道", "更新频道"),
    "delete_channel": ("资讯订阅与频道", "删除频道"),
    "merge_channels": ("资讯订阅与频道", "合并频道"),
    # 定时任务与子代理
    "send_delayed_message": ("定时任务与子代理", "延时发消息"),
    "send_recurring_message": ("定时任务与子代理", "周期发消息"),
    "schedule_agent_delay_job": ("定时任务与子代理", "延时唤醒"),
    "schedule_agent_at_time_job": ("定时任务与子代理", "定点唤醒"),
    "schedule_agent_cron_job": ("定时任务与子代理", "Cron唤醒"),
    "schedule_agent_interval_job": ("定时任务与子代理", "间隔唤醒"),
    "list_jobs": ("定时任务与子代理", "查定时任务"),
    "delete_job": ("定时任务与子代理", "删定时任务"),
    "spawn_subagent": ("定时任务与子代理", "后台子代理"),
    # 实用工具与群管
    "calc": ("实用工具与群管", "数学计算"),
    "encodings": ("实用工具与群管", "编解码哈希"),
    "subnet": ("实用工具与群管", "子网计算"),
    "nslookup": ("实用工具与群管", "DNS查询"),
    "nbnhhsh": ("实用工具与群管", "缩写翻译"),
    "cyber_daily": ("实用工具与群管", "赛博黄历"),
    "chat_history": ("实用工具与群管", "历史记录插件"),
    "read_forward": ("实用工具与群管", "读合并转发聊天记录"),
    "get_avatar": ("实用工具与群管", "读取缓存用户头像"),
    "message_ops": ("实用工具与群管", "撤回置顶"),
    "document_reader": ("实用工具与群管", "文档解析插件"),
    "feedback": ("实用工具与群管", "系统反馈"),
    "ping": ("实用工具与群管", "在线检测"),
    "about": ("实用工具与群管", "版本信息"),
    "alias": ("实用工具与群管", "别名管理"),
    "sys_persona": ("实用工具与群管", "查切人格"),
    "sys_explore": ("实用工具与群管", "B站探索"),
    "sys_verbose": ("实用工具与群管", "调试等级"),
    "sys_cancel": ("实用工具与群管", "中断任务"),
    # 管理员专用[仅超管]
    "read_document": ("管理员专用[仅超管]", "读PDF/Word/代码"),
    "shell": ("管理员专用[仅超管]", "终端Shell"),
    "admin_shell": ("管理员专用[仅超管]", "原生命令行"),
    "config": ("管理员专用[仅超管]", "系统配置"),
    "manage_acl": ("管理员专用[仅超管]", "黑白名单ACL"),
    "admin_affinity": ("管理员专用[仅超管]", "管理员改好感"),
    "admin_link": ("管理员专用[仅超管]", "跨平台绑账号"),
    "sys_maintenance": ("管理员专用[仅超管]", "维护开关"),
    "sys_reload": ("管理员专用[仅超管]", "热重载"),
    "skill_create_skill": ("管理员专用[仅超管]", "创建技能"),
    "skill_install_skill": ("管理员专用[仅超管]", "安装技能"),
    "skill_read_file": ("管理员专用[仅超管]", "读技能文件"),
    "skill_write_file": ("管理员专用[仅超管]", "写技能文件"),
}

# Bilingual synonym/keyword expansion for tool_search
_SEARCH_SYNONYM_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("画图", "生图", "改图", "海报", "表情包", "绘画", "图片生成", "修图", "draw", "image", "prompt", "sunburst"),
     ("image_gen", "skill_gpt_image_prompting", "md_render")),
    (("markdown", "latex", "公式", "渲染", "转图", "render"),
     ("md_render",)),
    (("股票", "a股", "美股", "港股", "etf", "大盘", "板块", "热力图", "stock", "heatmap"),
     ("sina_stock", "yahoo_stock", "heatmap", "liq_heatmap")),
    (("爆仓", "清算", "爆仓图", "清算图", "清算热力图", "coinglass", "liq", "liquidation", "磁吸"),
     ("liq_heatmap",)),
    (("链上", "土狗", "dex", "solana", "meme", "合约地址", "ca", "base", "bsc"),
     ("onchain_dex",)),
    (("预测", "赔率", "胜率", "选举", "polymarket", "巨鲸"),
     ("polymarket",)),
    (("usdt", "otc", "c2c", "出金", "入金", "u价", "泰达"),
     ("usdt_price",)),
    (("汇率", "外币", "外汇", "换汇", "结汇", "购汇", "牌价", "银联", "工行", "日元", "美元", "欧元", "英镑", "澳元", "港币", "fx", "currency", "exchange"),
     ("currencies", "rmbfx", "unionpay_card_fx", "icbc_exchange")),
    (("天气", "气温", "下雨", "台风", "云图", "雷达", "降水", "weather", "cma"),
     ("weather", "cma_pictures")),
    (("航班", "飞机", "起飞", "降落", "延误", "flight"),
     ("flight_tracker",)),
    (("时间", "时区", "几点", "世界时间", "timezone", "time"),
     ("world_time",)),
    (("好感", "好感度", "排行", "送礼", "赠送", "关系", "affinity"),
     ("query_affinity", "query_affinity_history", "gift_affinity", "affinity", "affinity_rank", "admin_affinity")),
    (("画像", "档案", "记忆", "遗忘", "忘掉", "profile", "memory"),
     ("update_profile", "forget_fact", "core_memory", "remember_fact")),
    (("订阅", "退订", "频道", "黑名单", "白名单", "过滤", "审核", "gatekeeper", "快讯全文", "feed", "channel", "subscribe"),
     ("subscribe_channel", "unsubscribe_channel", "list_channels", "list_my_subscriptions",
      "set_subscription_blacklist", "set_channel_gatekeeper", "get_feed_by_id",
      "add_channel", "update_channel", "delete_channel", "merge_channels")),
    (("定时", "提醒", "闹钟", "轮询", "周期", "延时", "cron", "任务", "后台", "子代理", "schedule", "reminder", "job", "subagent"),
     ("send_delayed_message", "send_recurring_message", "schedule_agent_delay_job",
      "schedule_agent_at_time_job", "schedule_agent_cron_job", "schedule_agent_interval_job",
      "list_jobs", "delete_job", "spawn_subagent")),
    (("文档", "pdf", "word", "docx", "读文件", "文件", "document"),
     ("read_document", "document_reader")),
    (("终端", "命令", "shell", "cmd", "powershell", "重启", "热重载", "维护", "配置", "拉黑", "封禁", "acl", "绑定", "admin"),
     ("shell", "admin_shell", "config", "manage_acl", "sys_maintenance", "sys_reload", "admin_link", "admin_affinity")),
    (("人格", "角色", "切换", "persona", "b站", "探索", "热梗", "调试", "verbose", "取消", "中断"),
     ("sys_persona", "sys_explore", "sys_verbose", "sys_cancel")),
    (("撤回", "置顶", "精华", "pin", "withdraw"),
     ("message_ops",)),
    (("转发", "合并转发", "聊天记录", "转发消息", "转发内容", "forward", "read_forward"),
     ("read_forward",)),
    (("头像", "avatar", "get_avatar", "查头像", "看头像", "换头像", "印象图"),
     ("get_avatar", "image_gen", "vision_analyze")),
    (("计算", "编码", "解码", "base64", "md5", "sha", "子网", "cidr", "dns", "域名", "缩写", "黄历", "反馈", "ping", "版本", "别名"),
     ("calc", "encodings", "subnet", "nslookup", "nbnhhsh", "cyber_daily", "feedback", "ping", "about", "alias")),
    (("技能", "skill", "手册", "安装技能", "创建技能"),
     ("skill_gpt_image_prompting", "skill_create_skill", "skill_install_skill", "skill_read_file", "skill_write_file")),
)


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
        """Return all tools this user is allowed to see (sorted deterministically for KV cache stability)."""
        su = is_superuser(frontend, user_id)
        return sorted(
            [
                entry.definition
                for entry in self._tools.values()
                if not entry.requires_superuser or su
            ],
            key=lambda d: d.name,
        )

    def get_core_tools_for_user(self, frontend: str, user_id: str) -> List[ToolDefinition]:
        """Return the compact eager core tool subset for Step 1.

        Falls back to all permitted tools when `tool_search` is not registered (e.g. minimal unit tests).
        Always sorted deterministically by name and identical across normal users & superusers.
        """
        if "tool_search" not in self._tools:
            return self.get_tools_for_user(frontend, user_id)
        su = is_superuser(frontend, user_id)
        return sorted(
            [
                entry.definition
                for name, entry in self._tools.items()
                if name in CORE_TOOL_NAMES and (not entry.requires_superuser or su)
            ],
            key=lambda d: d.name,
        )

    def get_deferred_catalog_text(self) -> str:
        """Build a compact, deterministic, user-invariant catalog of deferred tools for static system prompt."""
        if "tool_search" not in self._tools:
            return ""
        grouped: dict[str, list[tuple[str, str]]] = {cat: [] for cat in _DEFERRED_CATEGORY_ORDER}
        for name, entry in sorted(self._tools.items()):
            if name in CORE_TOOL_NAMES:
                continue
            meta = _DEFERRED_TOOL_META.get(name)
            if meta:
                cat, tag = meta
            elif entry.requires_superuser:
                cat = "管理员专用[仅超管]"
                tag = self._short_tag(entry.definition.description)
            elif name.startswith("skill_"):
                cat = "技能手册"
                tag = self._short_tag(entry.definition.description)
            else:
                cat = "其他扩展"
                tag = self._short_tag(entry.definition.description)
            grouped.setdefault(cat, []).append((name, tag))

        lines = []
        for cat in _DEFERRED_CATEGORY_ORDER:
            items = grouped.get(cat)
            if not items:
                continue
            items_str = ", ".join(f"{n}({t})" for n, t in items)
            lines.append(f"- {cat}: {items_str}")
        return "\n".join(lines)

    @staticmethod
    def _short_tag(desc: str) -> str:
        first_line = (desc or "").strip().splitlines()[0] if desc else ""
        first_line = re.sub(r"^\[SKILL\]\s*", "", first_line).strip()
        first_line = re.split(r"[。；;!！\n]", first_line)[0].strip()
        return first_line[:16] if len(first_line) > 16 else (first_line or "扩展工具")

    def search_deferred_tools_with_meta(
        self,
        query: str,
        frontend: str,
        user_id: str,
        max_results: int = 5,
    ) -> tuple[List[ToolDefinition], List[str]]:
        """Search permitted tools by exact `select:a,b` or keyword/synonym matching.

        Returns `(matched_definitions, denied_superuser_tool_names)`.
        Strictly enforces `requires_superuser` so non-superusers never receive privileged schemas.
        """
        q = (query or "").strip()
        if not q:
            return [], []

        su = is_superuser(frontend, user_id)
        limit = max(1, min(int(max_results or 5), 8))
        denied: list[str] = []

        # 1. Explicit `select:name1,name2` mode
        if q.lower().startswith("select:"):
            raw_names = re.split(r"[\s,，;；、]+", q[7:].strip())
            matched: list[ToolDefinition] = []
            seen: set[str] = set()
            for raw in raw_names:
                name = raw.strip()
                if not name or name in seen:
                    continue
                entry = self._tools.get(name)
                if not entry:
                    continue
                if entry.requires_superuser and not su:
                    denied.append(name)
                    continue
                seen.add(name)
                matched.append(entry.definition)
                if len(matched) >= limit:
                    break
            return matched, denied

        # 2. Check if query tokens are direct exact tool names (e.g. "weather" or "image_gen skill_gpt_image_prompting")
        raw_tokens = [t.strip() for t in re.split(r"[\s,，;；、/+]+", q) if t.strip()]
        if raw_tokens and all(t in self._tools for t in raw_tokens):
            matched = []
            seen = set()
            for name in raw_tokens:
                if name in seen:
                    continue
                entry = self._tools[name]
                if entry.requires_superuser and not su:
                    denied.append(name)
                    continue
                seen.add(name)
                matched.append(entry.definition)
                if len(matched) >= limit:
                    break
            return matched, denied

        # 3. Keyword + synonym scoring
        q_lower = q.lower()
        tokens = [t.lower() for t in raw_tokens if len(t) >= 1]
        # Extract CJK 2-char bigrams for natural Chinese queries like "查一下日元汇率"
        cjk_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", q_lower)
        bigrams: set[str] = set()
        for chunk in cjk_chunks:
            bigrams.add(chunk)
            for i in range(len(chunk) - 1):
                bigrams.add(chunk[i : i + 2])

        boosted_tools: dict[str, int] = {}
        for triggers, target_tools in _SEARCH_SYNONYM_GROUPS:
            if any(tr in q_lower for tr in triggers):
                for tname in target_tools:
                    boosted_tools[tname] = boosted_tools.get(tname, 0) + 45

        scored: list[tuple[int, int, str, ToolDefinition]] = []
        for name, entry in self._tools.items():
            if name == "tool_search":
                continue
            if entry.requires_superuser and not su:
                if name in tokens or name == q_lower:
                    denied.append(name)
                continue

            score = boosted_tools.get(name, 0)
            name_lower = name.lower()
            desc_lower = (entry.definition.description or "").lower()
            cat, tag = _DEFERRED_TOOL_META.get(name, ("", ""))
            tag_lower = f"{cat} {tag}".lower()

            if q_lower == name_lower:
                score += 120
            elif q_lower in name_lower:
                score += 60

            for tok in tokens:
                if tok == name_lower:
                    score += 100
                elif len(tok) >= 2 and tok in name_lower:
                    score += 35
                if len(tok) >= 2 and tok in tag_lower:
                    score += 30
                if len(tok) >= 2 and tok in desc_lower:
                    score += 15

            for bg in bigrams:
                if bg in tag_lower:
                    score += 20
                elif bg in desc_lower:
                    score += 10

            if score > 0:
                # Prefer deferred tools slightly over already-loaded core tools on tie
                deferred_bonus = 0 if name in CORE_TOOL_NAMES else 1
                scored.append((score, deferred_bonus, name, entry.definition))

        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
        return [item[3] for item in scored[:limit]], denied

    def search_deferred_tools(
        self,
        query: str,
        frontend: str,
        user_id: str,
        max_results: int = 5,
    ) -> List[ToolDefinition]:
        """Convenience wrapper returning matched ToolDefinitions."""
        matched, _ = self.search_deferred_tools_with_meta(query, frontend, user_id, max_results=max_results)
        return matched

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

