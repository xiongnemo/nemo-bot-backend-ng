# Nemo Bot Backend NG (Next Generation) 🐻

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Architecture: Dual-Pool ReAct](https://img.shields.io/badge/Architecture-Dual--Pool%20ReAct-success.svg)](#architecture-overview)

**Nemo Bot Backend NG** is the next-generation, high-performance backend for Nemo Bot. Redesigned from the ground up, it combines a highly scalable modular **Plugin System**, an autonomous **LLM Agent Loop (ReAct / CoT)**, and a resilient **Multi-Frontend Dispatching Architecture**.

---

## 🚀 Key Features

- **🌐 Multi-Platform Adapters (Ingress & Egress)**: Native adapters for **QQ** (`OneBot V11`, `Satori HTTP`, `go-cqhttp HTTP/WS`, `QQ Official BotPy`), **Telegram** (Chat + Inline Query), **Discord**, **WeChat (`NTChat`)**, and **Console CLI**.
- **🧠 Autonomous Agent Engine**: Built-in ReAct LLM Agent (`nemollm` supporting OpenAI/Responses API, Anthropic, Gemini & AxonHub with streaming/fallback), **deferred tool schema loading (`tool_search`)** for high KV-cache efficiency, dynamic personas/lore, and persistent multi-layer memory.
- **⚡ Dual-Tier Executor Architecture**: 
  - **`ThreadPoolExecutor`** (8 dispatch threads): Handles HTTP webhook ingress, routing, LLM ReAct loops, background vision tagging, avatar caching, and message dispatching without blocking Flask WSGI threads.
  - **`ProcessPoolExecutor`** (20 workers): Process-isolated execution for 50+ synchronous or CPU-heavy plugin tools (market K-line & liquidation heatmaps, paper trading, multimodal vision, image generation, LaTeX/Markdown rendering, etc.).
- **📡 External Feed Push & Subscription Engine (`/api/feed`)**: Authenticated webhook ingress allowing external scripts (Jinshi, EQN News, Odaily, Gate, GitHub, GZCTF, etc.) to push real-time events into channels with wildcard allowlist/denylist filtering, SQLite archival, and fan-out broadcast.
- **⏰ Built-in APScheduler Cron & Background Jobs**: Persisted in `data/jobs.sqlite` — daily Memory Reflection (`03:00`), Autonomous Meme Exploration (`03:30`), 30-second deterministic Paper Trading K-line sync (runs even in LLM maintenance mode), and dynamic user reminders.
- **🔌 Unified Plugin & Skill Ecosystem**: Python plugins in `plugins/` work both as slash commands and Agent tools; Markdown SOP skills in `data/skills/` hot-load without restart; zero-downtime hot reload via `/api/reload` or `/reload`.
- **🛡️ Robust Security & Exception Handling**: Centralized generic exception handling with HTTP/FTP status code mapping, superuser permission isolation, guest/maintenance mode (`SystemControl`), and HTTP 304 / remote-ID conditional avatar caching.

---

## 🏗️ Architecture Overview

```mermaid
flowchart TD
    subgraph Frontends["Chat Frontends & Adapters"]
        QQ["QQ Frontends (OneBot V11 / Satori / go-cqhttp / BotPy)"]
        TG["Telegram Bot (Chat & Inline Query)"]
        DC["Discord Bot"]
        WX["WeChat (NTChat) & Console CLI"]
    end

    subgraph External["External Push & Ops Triggers"]
        Feeds["Feed Ingest Scripts (Jinshi / EQN / Odaily / Gate / GitHub / GZCTF)"]
        Ops["Admin & Ops (/api/reload, /health)"]
    end

    subgraph Gateway["HTTP Ingress Gateway (Flask)"]
        Ingest["POST /ingest & /bot"]
        Inline["POST /api/inline"]
        FeedAPI["POST /api/feed & /api/channel"]
        ReloadAPI["POST /api/reload"]
    end

    subgraph Core["Backend NG Core"]
        BgHooks["Async Ingest Hooks (VisionTagger + AvatarCache 304)"]
        Router["Router, Ruleset & SystemControl"]
        Agent["LLM Agent Runner (ReAct + tool_search + Persona/Lore)"]
        FeedSvc["FeedService (Wildcard Allow/Deny Filter & Fan-out)"]
        Sender["Unified Sender (Rate-Limited Adapter Egress)"]
    end

    subgraph Pools["Dual-Tier Execution Pools"]
        TPool["ThreadPoolExecutor (8 Dispatch Threads)"]
        PPool["ProcessPoolExecutor (20 Isolated Plugin Workers)"]
    end

    subgraph Scheduler["APScheduler Engine (data/jobs.sqlite)"]
        Reflect["03:00 Daily: Memory Reflection"]
        Explore["03:30 Daily: Bilibili Lore Exploration"]
        PaperSync["Every 30s: Paper Trading K-Line Sync"]
        UserJobs["User Reminders & Monitors"]
    end

    subgraph Storage["Persistence & Caches"]
        SQLite["SQLite WAL (data/nemo.sqlite: Messages, State, Profiles, Feeds, PaperTrade)"]
        Assets["Local Stores (personas/, data/skills/, data/avatars/)"]
    end

    QQ & TG & DC & WX --> Ingest
    TG --> Inline
    Feeds --> FeedAPI
    Ops --> ReloadAPI

    Ingest --> TPool
    Inline --> PPool
    FeedAPI --> FeedSvc
    ReloadAPI -.-> Router

    TPool --> BgHooks
    TPool --> Router
    Router -->|Command Match| PPool
    Router -->|AI Escalation| Agent
    Agent -->|Parallel Tool Calling| PPool

    PPool --> Sender
    Agent --> Sender
    FeedSvc --> Sender
    PaperSync & UserJobs --> Sender

    Reflect & Explore -.->|"LLM Distillation"| SQLite
    Explore -.->|"Lore Update & Reload"| Assets
    PaperSync & UserJobs <--> SQLite

    BgHooks & Router & Agent & FeedSvc <--> SQLite
    Agent & BgHooks <--> Assets
    Sender -->|"Adapter Egress (Text / Image / Voice / Reply)"| Frontends
```

### Supported Platform Adapters (`adapters/`)

| Platform | Adapter Module(s) | Capabilities |
| :--- | :--- | :--- |
| **QQ** | `onebot`, `satori_http`, `cqhttp`, `cqhttp_ws`, `botpy` | Group/DM text, images, voice, reply quoting, merged forward reader (`get_forward_msg`), rate-limited egress |
| **Telegram** | `telegram` | Group/DM chat, media/sticker/GIF, reply threading, synchronous Inline Query (`/api/inline`), bot commands sync (`/api/tg_commands`) |
| **Discord** | `discord` | Guild/DM chat, attachments, reply quoting, Bot API avatar sync |
| **WeChat** | `ntchat` | Group/DM text & image delivery via NTChat |
| **CLI** | `console` | Local terminal interactive testing & debugging |

### HTTP Ingress & Push APIs (`app.py`)

| Endpoint | Purpose |
| :--- | :--- |
| `POST /ingest` *(compat: `/bot`)* | Unified message entry point for all chat frontends; triggers async `MessageStore` logging, `VisionTagger`, and `AvatarCache` before routing |
| `POST /api/inline` | Synchronous low-latency command evaluation for Telegram Inline Queries |
| `POST /api/feed` | Token-authenticated webhook for external scripts to push news/alerts into channels (supports wildcard whitelist/blacklist filtering & subscriber broadcast) |
| `POST /api/channel` | Dynamically create or register feed channels via webhook token |
| `POST /api/reload` | Zero-downtime hot reload for routing rules, plugin workers, Agent tool registry, personas/lore, `FeedService`, `SystemControl`, and `AvatarCache` |
| `GET /health` & `GET /api/tg_commands` | Health check and Telegram BotFather command list export |

### Scheduled Background Jobs (`scheduler/`)

| Schedule | Job ID | Description |
| :--- | :--- | :--- |
| Daily `03:00` | `system:reflection_job` | Distills past 24h chat logs into long-term user facts, group facts, and digests *(auto-skipped in LLM maintenance mode)* |
| Daily `03:30` | `system:exploration_job` | Searches trending Bilibili topics & hot comments, distills memes into `personas/cyber_mate_lore.md` and hot-reloads *(auto-skipped in LLM maintenance mode)* |
| Every `30s` | `system:paper_trading_sync` | Deterministic exchange K-line sync for simulated futures orders (limit fills, TP/SL, liquidations, direct reply to original order messages; runs independently of LLM maintenance mode) |
| Dynamic / One-shot | `user_notification_job` & monitors | User-scheduled reminders created via chat/Agent plus optional cron monitors (GitHub, Jinshi, GZCTF) |

---

## ⚙️ Configuration Boundaries

In `nemo-bot-backend-ng`, configuration is strictly divided into two distinct layers to guarantee security, process isolation, and runtime flexibility:

### 1. Static Infrastructure Layer (`config.yml`)
`config.yml` is reserved strictly for **infrastructure and deployment-level settings**. These settings are read-only at runtime and require a service restart to apply:
- LLM API keys, Base URLs, and Provider definitions (`llm.providers`).
- Network ports, webhook endpoints, and SSL settings (`server.port`).
- Hardcoded Superuser ID lists (`superusers: [...]`).
- Model fallbacks and default runtime parameters (`llm.models`).
> ⚠️ *Rule of Thumb*: If it contains a secret token, an IP address, or dictates how the bot physically binds to OS network interfaces, it belongs in `config.yml`. The Agent must **never** be granted permissions to mutate this file.

### 2. Dynamic Application Layer (`StateStore` / SQLite WAL)
Backed by SQLite in WAL (Write-Ahead Logging) mode, the `StateStore` (`data/nemo.sqlite`) manages **runtime business logic, user preferences, and agent memory**. It is designed for high-frequency dynamic mutation across worker processes:
- User and group-specific plugin preferences and verbose levels (`/verbose 0|1|2`).
- Dynamic alias mappings (`wt -> 天气`).
- Feature toggles (enabling/disabling specific plugins per chat scope).
- Long-term memory facts, conversation logs, and background job cursors.
> 💡 *Rule of Thumb*: If the configuration can be toggled via a chat command or learned autonomously by the Agent, it belongs in the `StateStore`.

---

## 🛠️ Installation & Quick Start

### 1. Prerequisites
- **Python 3.10+** (Recommended: Python 3.11 / 3.12)
- **uv** or standard `pip` package manager

### 2. Install Dependencies
```bash
# Using uv (Recommended)
uv pip install -r pyproject.toml

# Or using standard pip
pip install -e .
```

### 3. Initialize Configuration
Copy the template and configure your API keys:
```bash
cp config.yml.example config.yml
# Edit config.yml with your LLM provider credentials
```

### 4. Verify & Run
Before launching, run the mandatory health check to verify plugin integrity and routing schemas:
```bash
python app.py --check
```

If the health check passes:
```bash
python app.py
```

---

## 🧪 Testing

The repository includes a suite of unit and smoke tests located in `tests/`.

```bash
# Run all tests
python -m unittest discover tests/

# Run smoke tests
python -m unittest tests/test_smoke.py
```

---

## 📝 Plugin Development Guide

All legacy or new tools created in `plugins/` must adhere to the structural schema required by the core router and tool registry:

```python
from core.message import Message
from utilities import generic_exception_handler

# Required Module-Level Attributes
_name = "示例插件"
_command = ["example", "ex"]
_man = "用法: /example <参数>\n说明: 这是一个开发示例插件。"
_enabled = True
_tool_description = "提供给 LLM Agent 调用的详细功能描述，阐述该工具的输入输出期望。"

@generic_exception_handler
def bot_execute(message: Message, config: dict):
    # Note: To access DB inside worker processes, instantiate locally:
    from store.database import Database
    from store.state_store import StateStore
    db = Database()
    state_store = StateStore(db)
    
    # Plugin logic here...
    return "执行成功！"
```

---

## 🎭 Persona System (角色人格配置与热切换)

Nemo-bot 采用模块化解耦的角色人格体系，将**角色语气与人设（Persona）**和**底层系统执行铁律（System Rules）**彻底分离。

### 1. 角色文件规范 (`personas/*.md`)
所有角色均存放在 `personas/` 目录下，采用 **Markdown + YAML Frontmatter** 格式：

```markdown
---
id: "maid"
name: "露娜"
display_name: "露娜 🎀"
description: "温柔体贴、优雅细致的专属女仆助手"
creator: "nemo"
avatar: "🎀"
default: false
---

你是「露娜 (Luna)」，由 nemo 创造的专属贴心女仆与全能执事。
你优雅体贴、知书达理、全心全意陪伴大家并协助处理日常事务……
```

### 2. 交互指令与一键切换
| 指令 | 说明 |
| :--- | :--- |
| `/persona list` | 查看系统所有已加载角色及当前会话激活状态 |
| `/persona switch <角色ID>` | 将当前会话（群聊或私聊）一键切换为指定角色（如 `/persona switch maid`） |
| `/persona reset` | 恢复当前会话为全局默认角色 (`nemo`) |
| `/persona reload` | **热重载**角色库（修改或新增 Markdown 文件后直接生效，无需重启服务） |

---

## 🌐 Autonomous Nightly Exploration (夜间热梗自主探索与自我进化)

Nemo-bot 配备了**全网热点与热梗自主探索系统**。系统不仅会在每日凌晨自动巡航打捞高赞神评，还支持群内即时多话题搜索与常驻话题管理。

### 1. 核心工作机制
- **夜间自动巡航**：每日凌晨 **03:30**（紧随 03:00 的记忆反思任务），定时调度器自动按关注话题或全站热门搜索 B 站播放量最高的爆款视频；
- **大模型提纯**：自动拉取高赞神评（`mode=3`），提纯出【话题核心态势总结】、【流行切口黑话】与【实战神回复情境】；
- **伴生语料库入库与热进化**：沉淀写入 [`personas/cyber_mate_lore.md`](personas/cyber_mate_lore.md)，归档至 `data/discoveries/`，并自动热重载，实现**零重启秒级进化**！

### 2. 探索与话题管理指令
| 指令 | 说明 | 示例 |
| :--- | :--- | :--- |
| `/explore` | 即时执行全量常驻话题的热度探索与提纯 | `/explore` |
| `/explore <话题1> <话题2>...` | 即时搜索指定话题下**播放量/热度最高**的爆款视频并提取热梗 | `/explore 黑神话悟空 A股行情 蔚蓝档案` |
| `/explore <BV号>` | 针对指定 B 站爆款视频精准抓取神评注入人设库 | `/explore BV1GJ411x7h7` |
| `/explore topic list` | 查看当前所有夜间自动探索的常驻话题 | `/explore topic list` |
| `/explore topic add <话题>` | **一键添加新常驻话题**（保存在持久化 StateStore 中） | `/explore topic add 考公 考研 上岸` |
| `/explore topic remove <话题>` | 移除某个指定的常驻话题 | `/explore topic remove 炒股` |

### 3. 静态配置文件定义 (`config.yml`)
也可在 `config.yml` 中配置全局默认的夜间探索话题：
```yaml
exploration:
  topics:
    - "打工人 摸鱼"
    - "炒股 炒币 破防"
    - "游戏圈 抽象"
    - "二次元 新番"
```

---

## 📄 License

This project is licensed under the MIT License. Developed with ❤️ by Nemo & Antigravity.
