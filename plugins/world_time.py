"""
World Time Plugin (plugins/world_time.py)
-----------------------------------------
Displays current time across major world timezones or any specified IANA/tzdata timezone.
Ported from legacy nemo-bot-backend.
"""

from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_name = "世界时间"
_command = ["世界时间", "world_time"]
_man = """查询全球主要城市或指定时区的当前时间。
用法: {0} [IANA时区名(可选)]
例如: {0}
例如: {0} America/New_York
例如: {0} Europe/London
例如: {0} UTC"""

_tool_description = (
    "查询当前世界时间（包含运行时本地时间、中国标准时间、美国太平洋/中部/东部时间、欧洲中部时间、日本标准时间、澳大利亚东部时间），"
    "或查询指定 IANA/tzdata 时区的当前时间。"
    "参数(query)留空返回全部常用时区；传入 IANA 时区名（如 'America/New_York'、'Europe/London'、'UTC'）返回对应时区时间。"
)
_enabled = 1

# 2022-02-12 12:07:26 CST (+0800)
OUTPUT_FMT = "%Y-%m-%d %H:%M:%S %Z (%z)"

# CST
_TZ_CST = ZoneInfo("Asia/Shanghai")

# JST
_TZ_JST = ZoneInfo("Japan")

# Melbourne
_TZ_AEST = ZoneInfo("Australia/Melbourne")

# EST: UTC - 5, EDT (Daylight Saving): UTC - 4
_TZ_EST_EDT = ZoneInfo("US/Eastern")

# CST: UTC - 6, CDT (Daylight Saving): UTC - 5
_TZ_CST_CDT = ZoneInfo("US/Central")

# CET: UTC + 1, CEST (Daylight Saving): UTC + 2
_TZ_CET_CEST = ZoneInfo("Europe/Copenhagen")

# PST: UTC - 8, PDT (Daylight Saving): UTC - 7
_TZ_PST_PDT = ZoneInfo("US/Pacific")

_TZ_LOWER_MAP: dict[str, str] | None = None


def _resolve_timezone(name: str) -> tuple[str, ZoneInfo] | None:
    """Resolve an IANA/tzdata timezone name to its canonical name and ZoneInfo."""
    cleaned = (name or "").strip()
    if not cleaned:
        return None

    global _TZ_LOWER_MAP
    if _TZ_LOWER_MAP is None:
        _TZ_LOWER_MAP = {tz.lower(): tz for tz in available_timezones()}

    canonical = _TZ_LOWER_MAP.get(cleaned.lower(), cleaned)
    try:
        return canonical, ZoneInfo(canonical)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None


def world_time(target_timezone: str = "") -> str:
    now = datetime.now().astimezone()
    now_with_tz_str = now.strftime(OUTPUT_FMT)
    target_timezone = (target_timezone or "").strip()
    if target_timezone:
        resolved = _resolve_timezone(target_timezone)
        if resolved is None:
            return (
                f"404: nemo: 未知时区 {target_timezone}。请确保使用 tzdata 的时区名称。"
            )
        canonical_name, target_tz = resolved
        target_str = now.astimezone(target_tz).strftime(OUTPUT_FMT)
        return f"此运行时时间: {now_with_tz_str}\n{canonical_name}: {target_str}"

    cst_str = now.astimezone(_TZ_CST).strftime(OUTPUT_FMT)
    est_edt_str = now.astimezone(_TZ_EST_EDT).strftime(OUTPUT_FMT)
    cst_cdt_str = now.astimezone(_TZ_CST_CDT).strftime(OUTPUT_FMT)
    cet_cest_str = now.astimezone(_TZ_CET_CEST).strftime(OUTPUT_FMT)
    pst_pdt_str = now.astimezone(_TZ_PST_PDT).strftime(OUTPUT_FMT)
    aest_str = now.astimezone(_TZ_AEST).strftime(OUTPUT_FMT)
    jst_str = now.astimezone(_TZ_JST).strftime(OUTPUT_FMT)
    return (
        f"此运行时时间: {now_with_tz_str}\n"
        f"中国标准时间: {cst_str}\n"
        f"============\n"
        f"太平洋时间（伯克利、西雅图、森尼韦尔）: {pst_pdt_str}\n"
        f"中部时间（芝加哥、圣路易斯）: {cst_cdt_str}\n"
        f"东部时间（纽约、波士顿、剑桥、多伦多）: {est_edt_str}\n"
        f"欧洲中部时间（丹麦、瑞士）: {cet_cest_str}\n"
        f"日本标准时间: {jst_str}\n"
        f"澳大利亚东部时间（悉尼、墨尔本）: {aest_str}"
    )


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    args = (message.request.args or "").strip()
    logger.debug("world_time invoked with args=%r", args)
    result = world_time(args)
    message.reply(result)
