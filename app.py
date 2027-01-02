"""
app.py — The Flask entry point for nemo-bot-backend-ng.
"""

from __future__ import annotations

import os
import logging
import uuid
import time
from concurrent_log_handler import ConcurrentRotatingFileHandler
import sys

from flask import Flask, jsonify, request

from core.types import IngestMessage
from nemollm.registry import init_registry
from routing import Router, Ruleset
from runtime.executor import Executor
from runtime.sender import Sender
from runtime import context
from store.database import Database
from store.conversation_store import ConversationStore
from store.message_store import MessageStore
from store.state_store import StateStore
from core.feed_service import FeedService
from agent.tool_registry import ToolRegistry
from agent.tool_executor import ToolExecutor
from agent.builtin_tools import register_builtin_tools
from agent.superuser_tools import register_superuser_tools
from agent.runner import AgentRunner
from scheduler.engine import SchedulerEngine
from scheduler.jobs import register_all_jobs
import config as app_config

# Create logs directory if it doesn't exist
os.makedirs("logs", exist_ok=True)

# Configure stdout / stderr for UTF-8 safety on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s in %(module)s: %(message)s",
    handlers=[
        ConcurrentRotatingFileHandler("logs/bot.log", "a", 10 * 1024 * 1024, backupCount=30, encoding="utf-8"),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)

# ======================================================================
# Globals / Dependencies (initialized in setup)
# ======================================================================

app = Flask(__name__)

db: Database = None
state_store: Any = None
msg_store: MessageStore = None
conv_store: ConversationStore = None
executor: Executor = None
sender: Sender = None
feed_service: FeedService = None
ruleset: Ruleset = None
router: Router = None
tool_registry: ToolRegistry = None
tool_executor: ToolExecutor = None
agent_runner: AgentRunner = None
scheduler: SchedulerEngine = None
system_control: Any = None


def setup():
    global db, state_store, msg_store, conv_store, executor, sender, feed_service
    global ruleset, router, tool_registry, tool_executor, agent_runner, scheduler, system_control
    
    logger.info("Initializing nemo-bot-backend-ng...")

    import sys
    is_check_mode = len(sys.argv) > 1 and sys.argv[1] == "--check"

    # 1. Stores
    db = Database()
    state_store = StateStore(db)
    msg_store = MessageStore(db)
    conv_store = ConversationStore(db)

    # 2. Runtime
    executor = Executor(plugin_workers=20, dispatch_workers=8)
    sender = Sender()
    
    feed_service = FeedService(db, sender)
    
    from runtime import context
    context.sender = sender
    context.state_store = state_store
    context.db = db

    from store.affinity_store import AffinityStore
    from store.profile_store import ProfileStore
    from store.topic_store import TopicStore
    context.profile_store = ProfileStore(state_store)
    context.affinity_store = AffinityStore(state_store, profile_store=context.profile_store)
    context.topic_store = TopicStore(db)

    from store.user_thread import UserThreadStore
    from store.group_digest import GroupDigestStore
    context.user_thread_store = UserThreadStore(state_store)
    context.group_digest_store = GroupDigestStore(state_store, db)
    context.msg_store = msg_store

    from store.persona_store import PersonaStore
    personas_dir = os.path.join(os.path.dirname(__file__), "personas")
    context.persona_store = PersonaStore(personas_dir, state_store)

    from store.file_store import FileStore
    context.file_store = FileStore(db)

    from core.avatar_cache import AvatarCache
    context.avatar_cache = AvatarCache(state_store)

    from store.system_control import SystemControl
    system_control = SystemControl(state_store)
    context.system_control = system_control

    from core.paper_trading import PaperTradingService
    context.paper_trading_service = PaperTradingService(db, sender=sender, state_store=state_store)

    # 3. LLM
    init_registry(app_config.backend_config.get("llm", {}))

    # 4. Routing
    from routing.router import Router
    from routing.ruleset import Ruleset
    ruleset = Ruleset()
    ruleset.load_defaults()

    agent_cfg = app_config.backend_config.get("agent", {})
    router = Router(
        ruleset=ruleset,
        state_store=state_store,
        bot_names=agent_cfg.get("bot_names", ["nemo"]),
        trigger_prefixes=agent_cfg.get("trigger_prefixes", ["nemonemo"]),
    )
    context.ruleset = ruleset
    context.router = router

    # 5. Scheduler
    scheduler = SchedulerEngine(db, sender, state_store)
    context.scheduler = scheduler

    # 6. Tools
    from agent.tool_registry import ToolRegistry
    from agent.tool_executor import ToolExecutor
    from agent.builtin_tools import register_builtin_tools
    tool_registry = ToolRegistry()
    
    # Set context globals early so scheduler jobs can use them
    context.executor = executor
    
    from agent.superuser_tools import register_superuser_tools
    register_builtin_tools(tool_registry, msg_store, state_store, scheduler)
    register_superuser_tools(tool_registry, state_store)

    tool_registry.load_defaults()
    context.tool_registry = tool_registry
    tool_executor = ToolExecutor(tool_registry, executor, state_store, sender, scheduler)
    context.tool_executor = tool_executor
    
    from nemollm.memory import ConversationMemory
    mem = ConversationMemory(conv_store)
    agent_cfg = app_config.backend_config.get("agent", {})
    agent_runner = AgentRunner(
        memory=mem,
        state_store=state_store,
        tool_registry=tool_registry,
        tool_executor=tool_executor,
        max_steps=agent_cfg.get("max_steps", 8),
    )
    context.agent_runner = agent_runner

    register_all_jobs(scheduler)
    scheduler.start()

    logger.info("Initialization complete.")


# ======================================================================
# Flask Endpoints (defined at module level so Flask sees them)
# ======================================================================

@app.route("/ingest", methods=["POST"])
def ingest():
    """The unified entry point for all frontends."""
    payload = request.get_json()
    if not payload:
        logger.warning("Ingest failed: Empty or invalid JSON payload")
        return jsonify(error="Empty payload"), 400

    # Non-blocking dispatch
    executor.submit_dispatch(_handle_ingest, payload)
    return jsonify(status="accepted"), 202


@app.route("/bot", methods=["POST"])
def bot_compat():
    """Legacy compatibility endpoint."""
    return ingest()


@app.route("/man", methods=["POST"])
def man_compat():
    """Legacy man endpoint."""
    payload = request.get_json()
    executor.submit_dispatch(_handle_man, payload)
    return jsonify(status="accepted"), 202


@app.route("/explain", methods=["POST"])
def explain_compat():
    """Legacy explain endpoint."""
    payload = request.get_json()
    executor.submit_dispatch(_handle_explain, payload)
    return jsonify(status="accepted"), 202

@app.route('/health', methods=['GET'])
def health_check():
    return jsonify({"status": "ok"})

@app.route('/api/feed', methods=['POST'])
def receive_feed():
    """Webhook for external scripts to push feeds."""
    # Auth
    valid_tokens = app_config.get_webhook_tokens()
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip()
    if valid_tokens and token not in valid_tokens:
        return jsonify({"error": "Unauthorized"}), 401

    payload = request.json
    if not payload:
        logger.warning("Feed ingest failed: Invalid or missing JSON payload")
        return jsonify({"error": "Invalid JSON payload"}), 400

    success, msg, status_code = feed_service.handle_incoming_feed(payload)
    if not success:
        logger.warning(f"Feed ingest failed: {status_code} - {msg}. Payload snippet: {str(payload)[:500]}")
        return jsonify({"error": msg}), status_code
        
    return jsonify({"message": msg}), status_code

@app.route('/api/channel', methods=['POST'])
def create_channel():
    """API to create a new feed channel."""
    valid_tokens = app_config.get_webhook_tokens()
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.replace("Bearer ", "").strip()
    if valid_tokens and token not in valid_tokens:
        return jsonify({"error": "Unauthorized"}), 401

    payload = request.json
    if not payload:
        logger.warning("Channel creation failed: Invalid or missing JSON payload")
        return jsonify({"error": "Invalid JSON payload"}), 400
        
    channel_name = payload.get("name")
    description = payload.get("description", "")
    enable_gatekeeper = 1 if payload.get("enable_gatekeeper", True) else 0
    if not channel_name:
        logger.warning(f"Channel creation failed: Missing channel 'name'. Payload snippet: {str(payload)[:500]}")
        return jsonify({"error": "Missing channel 'name'"}), 400

    try:
        conn = db.get_conn()
        conn.execute("INSERT INTO channels (name, description, enable_gatekeeper) VALUES (?, ?, ?)", (channel_name, description, enable_gatekeeper))
        conn.commit()
        return jsonify({"message": f"Channel '{channel_name}' created successfully."}), 201
    except Exception as e:
        if "UNIQUE" in str(e):
            return jsonify({"error": f"Channel '{channel_name}' already exists."}), 409
        return jsonify({"error": str(e)}), 500


@app.route("/api/reload", methods=["GET", "POST"])
def reload_backend():
    """Hot-reload routing rules, personas, plugin metadata, and feed service without restarting."""
    global ruleset, router, feed_service
    from routing.ruleset import Ruleset
    from runtime import context
    new_ruleset = Ruleset()
    new_ruleset.load_defaults()
    router.ruleset = new_ruleset
    ruleset = new_ruleset
    context.ruleset = new_ruleset

    persona_cnt = context.persona_store.reload() if getattr(context, "persona_store", None) else 0
    tools_cnt = 0
    if getattr(context, "tool_registry", None):
        if hasattr(context.tool_registry, "reload_plugins"):
            tools_cnt = context.tool_registry.reload_plugins()
        else:
            tools_cnt = len(context.tool_registry.get_all_definitions())

    feed_service_reloaded = False
    try:
        import importlib
        import store.system_control
        importlib.reload(store.system_control)
        from store.system_control import SystemControl
        if getattr(context, "state_store", None):
            context.system_control = SystemControl(context.state_store)
            system_control = context.system_control
            logger.info("Hot-reloaded system_control successfully")

        import core.feed_service
        importlib.reload(core.feed_service)
        from core.feed_service import FeedService
        feed_service = FeedService(db, sender)
        feed_service_reloaded = True
        logger.info("Hot-reloaded feed_service successfully")
    except Exception as e:
        logger.exception("Failed to hot-reload feed_service: %s", e)

    # Restart worker process pool so background workers reload fresh plugin code
    if getattr(context, "executor", None) and hasattr(context.executor, "restart_plugin_pool"):
        try:
            context.executor.restart_plugin_pool()
        except Exception as e:
            logger.warning("Failed to restart plugin pool in /api/reload: %s", e)

    logger.info("Hot-reloaded %d routing rules, %d personas, and %d tools via /api/reload (feed_service: %s)", len(ruleset.rules), persona_cnt, tools_cnt, feed_service_reloaded)
    return jsonify({
        "status": "ok",
        "rules_count": len(ruleset.rules),
        "personas_count": persona_cnt,
        "tools_count": tools_cnt,
        "feed_service_reloaded": feed_service_reloaded,
    })


@app.route('/api/inline', methods=['POST'])
def inline_eval():
    """Synchronous command evaluation endpoint for Telegram Inline Query."""
    payload = request.get_json()
    if not payload:
        return jsonify({"error": "Invalid or missing JSON payload"}), 400

    query = (payload.get("query") or "").strip()
    frontend_name = payload.get("frontend", "telegram")
    user_id = str(payload.get("context", {}).get("user_id", "guest"))
    user_name = str(payload.get("context", {}).get("user_name", "User"))
    group_id = str(payload.get("context", {}).get("group_id", ""))

    if not query:
        return jsonify({
            "status": "ok",
            "type": "suggestions",
            "suggestions": [
                {"title": "银联卡汇率 (upfx)", "command": "upfx USD", "description": "查询银联实时汇率 (例: upfx USD / upfx JPY)"},
                {"title": "加密货币行情 (ticker)", "command": "ticker BTC", "description": "查询代币实时价格行情 (例: ticker BTC)"},
                {"title": "人民币外汇牌价 (rmbfx)", "command": "rmbfx USD", "description": "查询中国银行外汇牌价 (例: rmbfx JPY)"},
                {"title": "天气预报 (weather)", "command": "weather 上海", "description": "查询实时天气预报 (例: weather 北京)"},
                {"title": "全量指令手册 (help)", "command": "help", "description": "查看 Nemo 机器人帮助与插件使用说明"},
            ]
        })

    # Prepare IngestMessage payload
    ingest_payload = {
        "frontend": frontend_name,
        "context": {
            "group_id": group_id,
            "group_name": "",
            "user_id": user_id,
            "user_name": user_name,
            "message_id": f"inline_{int(time.time() * 1000)}",
            "self_id": "",
            "ated": True,
            "avatar_info": "",
            "avatar_photo": "",
            "frontend_system_info": "inline_query"
        },
        "request": {
            "command": "",
            "args": query,
            "imgs": [],
            "raw_message": query,
            "reply_to": None
        }
    }

    try:
        msg = IngestMessage.from_dict(ingest_payload)
        route = router.route(msg)

        if route.mode == "command" and route.plugin:
            ingest_payload["request"]["command"] = route.plugin
            ingest_payload["request"]["args"] = route.args

            from config import backend_config
            res_dict = executor.run_plugin_sync(ingest_payload, route.plugin, backend_config, timeout=8.0)
            actions = res_dict.get("actions", [])
            texts = [a.get("text", "") for a in actions if a.get("text")]
            result_text = "\n".join(texts).strip() if texts else "（指令执行完毕，无输出）"
            photo_urls = [a.get("photo_url") for a in actions if a.get("photo_url")]
            photo_url = photo_urls[0] if photo_urls else None
            photo_base64 = None
            if photo_url and os.path.exists(photo_url):
                try:
                    import base64
                    with open(photo_url, "rb") as img_f:
                        photo_base64 = base64.b64encode(img_f.read()).decode("utf-8")
                except Exception as e:
                    logger.warning("Failed to encode photo_url %s to base64: %s", photo_url, e)
            return jsonify({
                "status": "ok",
                "type": "command_result",
                "plugin": route.plugin,
                "query": query,
                "title": f"[{route.plugin}] {query}",
                "text": result_text,
                "photo_url": photo_url,
                "photo_urls": photo_urls,
                "photo_base64": photo_base64
            })

        return jsonify({
            "status": "ok",
            "type": "unhandled",
            "title": f"未匹配快捷指令: {query}",
            "text": f"输入 '{query}' 未匹配到可直接执行的命令。可以尝试输入 'upfx USD' 或 'ticker BTC'。"
        })
    except Exception as e:
        logger.exception("Failed to evaluate inline query: %s", query)
        return jsonify({
            "status": "error",
            "type": "command_result",
            "title": f"执行异常: {query}",
            "text": f"500: nemo: 执行发生异常: {e}"
        }), 200


def get_telegram_commands_list() -> list[dict]:
    """Scan all enabled plugins and generate a list of Telegram-compatible commands."""
    import re
    from plugins import get_loaded_plugins

    results = []
    seen = set()

    def clean_desc(name: str, man: str, desc: str) -> str:
        param_hint = ""
        if man:
            m = re.search(r"用法[:：]\s*(?:/?[a-zA-Z0-9_]+)?\s*([<\[].*?[>\]])", man)
            if m:
                param_hint = " " + m.group(1).strip()
        if name:
            base = name.strip()
            if param_hint and param_hint not in base:
                base += param_hint
            return base[:100]
        if desc:
            return desc.strip().split("\n")[0][:100]
        return "实用工具"

    loaded_plugins = get_loaded_plugins()
    for mod_name, mod in loaded_plugins.items():
        try:
            if not getattr(mod, "_enabled", True):
                continue
            # Skip hidden/private plugins (e.g. ctj) from public Telegram menu tips
            if getattr(mod, "_hide_from_agent", False) is True:
                continue
            cmds = getattr(mod, "_command", [])
            pname = getattr(mod, "_name", "")
            man = getattr(mod, "_man", "")
            desc = getattr(mod, "_tool_description", "")

            description = clean_desc(pname, man, desc)

            for c in cmds:
                c_clean = c.strip().lower()
                # Telegram commands: 1-32 chars, only lowercase alphanumeric and underscores
                if re.match(r"^[a-z0-9_]{1,32}$", c_clean):
                    if c_clean not in seen:
                        seen.add(c_clean)
                        results.append({"command": c_clean, "description": description})
        except Exception:
            continue

    results.sort(key=lambda x: x["command"])
    return results


@app.route('/api/tg_commands', methods=['GET'])
def get_tg_commands():
    """Returns Telegram-compatible bot commands list in both JSON and text format."""
    commands = get_telegram_commands_list()
    text_format = "\n".join(f"{c['command']} - {c['description']}" for c in commands)
    return jsonify({
        "status": "ok",
        "count": len(commands),
        "commands": commands,
        "text": text_format
    })


# ======================================================================
# Dispatch Workers
# ======================================================================

def _handle_ingest(payload: dict):
    try:
        msg = IngestMessage.from_dict(payload)
        
        if msg.reply_to and "message_id" in msg.reply_to:
            reply_id = msg.reply_to["message_id"]
            if not msg_store.exists(reply_id):
                msg_store.ingest(
                    frontend=msg.frontend, group_id=msg.group_id, user_id=msg.reply_to.get("user_id", ""),
                    user_name=msg.reply_to.get("user_name", ""), text=msg.reply_to.get("text", ""), message_id=reply_id,
                    ated=False, imgs=[], raw_message="", timestamp=msg.reply_to.get("timestamp") or (msg.timestamp - 1)
                )

        msg_store.ingest(
            frontend=msg.frontend, group_id=msg.group_id, user_id=msg.user_id,
            user_name=msg.user_name, text=msg.text, message_id=msg.message_id,
            ated=msg.ated, imgs=msg.imgs, raw_message=msg.raw_message, timestamp=msg.timestamp
        )

        # Passive non-blocking user & bot avatar caching (O(1) fast-path within 24h TTL)
        acache = getattr(context, "avatar_cache", None)
        if acache is not None:
            acache.maybe_cache_async(executor, msg.frontend, msg.user_id, msg.user_name)
            if msg.self_id:
                acache.maybe_cache_async(executor, msg.frontend, msg.self_id, "Bot")

        if msg.imgs:
            sys_ctrl = getattr(context, "system_control", None)
            if sys_ctrl is None or sys_ctrl.is_tagging_enabled():
                from agent.vision_tagger import async_tag_images
                executor.submit_dispatch(async_tag_images, msg.imgs, msg.message_id, state_store)
            else:
                logger.info("[VisionTagger] Background image tagging skipped (disabled by system_control)")

        # --- Alias Interception Start ---
        first_word = msg.full_text.split()[0] if msg.full_text.strip() else ""
        if first_word:
            alias_target = state_store.get("alias", "global", first_word)
            if alias_target:
                # Replace the first word with the alias target
                msg.full_text = alias_target + msg.full_text[len(first_word):]
                msg.text = alias_target + msg.text[len(first_word):]
                logger.info("Alias expanded: %s -> %s", first_word, alias_target)
        # --- Alias Interception End ---

        # --- File Ingestion and Recording Start ---
        saved_files = []
        if msg.files:
            logger.info(
                "[File Ingest] Received %d file(s) from %s in %s (Msg #%s)",
                len(msg.files), msg.user_id, msg.group_id or "DM", msg.message_id
            )
            from runtime import context as rt_context
            fstore = getattr(rt_context, "file_store", None)
            if fstore:
                for f_info in msg.files:
                    try:
                        rec = fstore.save_and_record_file(
                            f_info,
                            frontend=msg.frontend,
                            group_id=msg.group_id,
                            user_id=msg.user_id,
                            message_id=msg.message_id,
                        )
                        saved_files.append(rec)
                        logger.info(
                            "[File Ingest] Ingested file #%s: '%s' (%d bytes, mime: %s, local: %s)",
                            rec.get("id"), rec.get("file_name"), rec.get("file_size", 0),
                            rec.get("mime_type", ""), "YES" if rec.get("local_path") else "PENDING"
                        )
                    except Exception as fe:
                        logger.warning("Failed to save and record incoming file %s: %s", f_info, fe)
        # --- File Ingestion and Recording End ---

        route = router.route(msg)
        logger.info(
            "Routed message %r (from %s in %s) -> mode: %s, plugin: %s, args: %r",
            msg.text, msg.user_id, msg.group_id or "DM", route.mode, route.plugin, route.args
        )

        from core.message import Message
        raw_msg = Message(payload)
        raw_msg.request.files = saved_files
        payload["request"]["files"] = saved_files

        # --- ACL Logic Start ---
        from config import is_superuser, get_platform, get_rejection_phrases
        import random
        
        platform = get_platform(msg.frontend)
        link_key = f"{platform}:{msg.user_id}"
        primary_uid = state_store.get("user_link", "global", link_key, default=msg.user_id)
        
        is_su = is_superuser(msg.frontend, msg.user_id)

        # File Security Policy: Non-superusers CANNOT process non-image files!
        if not is_su:
            def _is_image_file(f: dict) -> bool:
                fname = (f.get("file_name") or f.get("name") or "").lower()
                mtype = (f.get("mime_type") or "").lower()
                if mtype.startswith("image/"):
                    return True
                return fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".tiff", ".svg"))

            non_img_files = [f for f in saved_files if not _is_image_file(f)]
            if non_img_files and route.mode == "agent":
                logger.info(
                    "Non-superuser %s sent non-image file(s) %s to agent. Rejecting due to security risk.",
                    msg.user_id, [f.get("file_name") for f in non_img_files]
                )
                from core.types import Action
                rejection = "抱歉，由于安全风险，我无法处理未知文件（如 Word、PDF 等），该操作需要由 Bot 超级管理员来处理。"
                sender.deliver_actions(payload, [Action(kind="reply", text=rejection)])
                return

        if not is_su and route.mode in ["command", "agent"]:
            global_blacklist = state_store.get("acl", "global", "blacklist", default=[])
            target_user = f"user_{primary_uid}"
            target_group = f"group_{msg.group_id}" if msg.group_id else None
            
            if target_user in global_blacklist or (target_group and target_group in global_blacklist):
                logger.info("User %s (or group) is globally blacklisted.", target_user)
                if route.mode == "agent":
                    phrases = get_rejection_phrases()
                    rejection = random.choice(phrases) if phrases else "Nemo 并不是很想跟你讲话。"
                    from core.types import Action
                    sender.deliver_actions(payload, [Action(kind="reply", text=rejection)])
                return
                
            if route.mode in ["command", "agent"]:
                plugin_name = route.plugin if route.mode == "command" else "agent"
                
                whitelist = state_store.get("acl", f"plugin_{plugin_name}", "whitelist", default=[])
                blacklist = state_store.get("acl", f"plugin_{plugin_name}", "blacklist", default=[])
                
                if whitelist and blacklist:
                    logger.error("Plugin/Agent %s has BOTH whitelist and blacklist. Rejecting.", plugin_name)
                    return
                    
                allowed = True
                if whitelist:
                    allowed = target_user in whitelist or (target_group and target_group in whitelist)
                elif blacklist:
                    allowed = target_user not in blacklist and (not target_group or target_group not in blacklist)
                    
                if not allowed:
                    logger.info("User %s is unauthorized for %s. Silently dropping.", target_user, plugin_name)
                    return

        # --- ACL Logic End ---

        # --- Affinity Tracking Start ---
        try:
            from runtime import context as rt_context
            if rt_context.affinity_store is not None:
                rt_context.affinity_store.record_message(
                    primary_uid, engaged=route.mode in ("command", "agent")
                )
        except Exception:
            logger.exception("Affinity tracking failed")
        # --- Affinity Tracking End ---

        # --- Group Ambient Digest (L1) Start ---
        try:
            from runtime import context as rt_context
            sys_ctrl = getattr(rt_context, "system_control", None)
            if sys_ctrl is None or sys_ctrl.is_jobs_enabled():
                if msg.group_id and rt_context.group_digest_store is not None:
                    if rt_context.group_digest_store.record(msg.group_id):
                        executor.submit_dispatch(rt_context.group_digest_store.compress, msg.group_id)
        except Exception:
            logger.exception("Group digest tracking failed")
        # --- Group Ambient Digest (L1) End ---

        if route.mode == "command":
            _execute_command(raw_msg, route)
        elif route.mode == "agent":
            sys_ctrl = getattr(context, "system_control", None)
            if sys_ctrl and not sys_ctrl.is_agent_chat_enabled():
                if not sys_ctrl.is_group_whitelisted(msg.group_id):
                    reason = sys_ctrl.get_maintenance_reason()
                    logger.info(
                        "[SystemControl] Chat Agent disabled. Explicit invocation from %s (group: %s) intercepted. Replying reason: %s",
                        msg.user_id, msg.group_id or "DM", reason
                    )
                    from core.types import Action
                    sender.deliver_actions(payload, [Action(kind="reply", text=reason)])
                    return

            run_id = uuid.uuid4().hex[:6]
            def observer_callback(actions):
                sender.deliver_actions(payload, actions)
            
            agent_query = route.query
            if msg.reply_to:
                if "text" in msg.reply_to:
                    reply_user = msg.reply_to.get("user_name") or msg.reply_to.get("user_id") or "未知"
                    reply_id = msg.reply_to.get("message_id", "未知ID")
                    agent_query = f"【引用了消息】({reply_user}/{reply_id}): {msg.reply_to['text']}\n【回复】: {agent_query}"
                if msg.reply_to.get("imgs"):
                    msg.imgs.extend(msg.reply_to["imgs"])
                    raw_msg.request.imgs.extend(msg.reply_to["imgs"])
            
            actions = agent_runner.run(raw_msg, agent_query, run_id=run_id, observer=observer_callback)
            sender.deliver_actions(payload, actions)
        elif route.mode == "man":
            _handle_man(payload, route)
        elif route.mode == "explain":
            _handle_explain(payload, route)
        elif route.mode == "silent":
            pass

    except Exception as e:
        logger.exception("Error in dispatch worker")
        try:
            from core.types import Action
            sender.deliver_actions(payload, [Action(kind="reply", text=f"500: nemo: 内部错误 (Internal Server Error) - {str(e)}")])
        except Exception as inner_e:
            logger.error("Failed to send error message back: %s", inner_e)


def _execute_command(msg, route):
    logger.info(
        "[Command Triggered] Plugin: %s | Args: %r | User: %s | Group: %s",
        route.plugin, route.args, msg.context.user_id, msg.context.group_id or "DM"
    )
    config = state_store.get_plugin_config(route.plugin)
    
    # We mutate the MessageRequest args for the plugin to see exactly what matched
    msg_dict = msg.to_dict()
    original_text = msg_dict["request"].get("args", "")
    if not msg_dict["request"].get("raw_message"):
        msg_dict["request"]["raw_message"] = original_text
    msg_dict["request"]["args"] = route.args
    msg_dict["request"]["command"] = route.plugin
    
    result = executor.run_plugin_sync(msg_dict, route.plugin, config)
    sender.deliver(msg_dict, result)
    
    if result.get("config") and result["config"] != config:
        state_store.set_plugin_config(route.plugin, result["config"])


def _handle_man(payload: dict, route):
    from plugins import get_loaded_plugins

    loaded_plugins = get_loaded_plugins()
    args = getattr(route, "args", "").strip()
    msg = IngestMessage.from_dict(payload)
    reply_text = ""

    if not args:
        reply_text = "nemo-bot 操作手册实用程序。\n以下是 [该插件所有可能的指令] 和 [该插件简介] 。\n"
        for module_name, mod in loaded_plugins.items():
            try:
                cmds = getattr(mod, "_command", [])
                name = getattr(mod, "_name", module_name)
                if cmds:
                    reply_text += f"{' '.join(cmds)} ({module_name}): {name}\n"
            except Exception:
                continue
        reply_text += "使用 man [该插件可能的指令] 来查看对应插件的操作手册。"
    else:
        found_mod = None
        args_lower = args.lower()
        for module_name, mod in loaded_plugins.items():
            try:
                cmds = getattr(mod, "_command", [])
                if args_lower in [c.lower() for c in cmds] or args_lower == module_name.lower():
                    found_mod = mod
                    break
            except Exception:
                continue
        if found_mod:
            name = getattr(found_mod, "_name", args)
            man_text = getattr(found_mod, "_man", "该指令未提供手册。")
            reply_text = f"nemo-bot 操作手册实用程序。\n{name}\n{man_text}"
            logger.info("[Man] Found manual for %r: plugin %s (%s)", args, getattr(found_mod, "__name__", ""), name)
        else:
            reply_text = f"未找到指令 '{args}' 对应的手册，可以使用 EXPLAIN 指令来进行诊断。"
            logger.info("[Man] No manual found for %r", args)

    from core.types import Action
    sender.deliver_actions(payload, [Action(kind="reply", text=reply_text)])

def _handle_explain(payload: dict, route):
    msg = IngestMessage.from_dict(payload)
    args = getattr(route, "args", "")
    
    reply_text = (
        f"nemo-bot EXPLAIN 和诊断实用程序。\n"
        f"你当前解析出的指令为: {route.mode if route.mode else '未知'}\n"
        f"你当前提供的参数为: {args}\n"
        f"你的 ID 是: {msg.user_id} {'，当前在群组 ID ' + str(msg.group_id) + ' 中' if msg.group_id else ''}"
    )
    from core.types import Action
    sender.deliver_actions(payload, [Action(kind="reply", text=reply_text)])


# ======================================================================
# Main Entry Point
# ======================================================================

if __name__ == "__main__":
    import multiprocessing
    import sys
    multiprocessing.freeze_support()  # Required for Windows ProcessPoolExecutor

    setup()

    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        logger.info("Initialization check passed successfully!")
        print("OK")
        sys.exit(0)

    if "--export-tg-commands" in sys.argv:
        cmds = get_telegram_commands_list()
        for c in cmds:
            print(f"{c['command']} - {c['description']}")
        sys.exit(0)

    # Kick off an immediate non-blocking offline catch-up sync for active paper-trading positions/orders
    if getattr(context, "paper_trading_service", None) and executor:
        executor.submit_dispatch(context.paper_trading_service.sync_all_active)

    import atexit
    import signal
    import os

    _cleaned_up = False

    def do_cleanup():
        global _cleaned_up
        if _cleaned_up:
            return
        _cleaned_up = True
        logger.info("Shutting down nemo-bot...")
        if scheduler:
            try:
                scheduler.shutdown(wait=False)
            except Exception:
                pass
        if executor:
            try:
                executor.shutdown(wait=False)
            except Exception:
                pass
        if hasattr(state_store, "close"):
            try:
                state_store.close()
            except Exception:
                pass

    @atexit.register
    def cleanup():
        do_cleanup()

    def sigint_handler(signum, frame):
        logger.info("Interrupt received (Ctrl+C). Exiting immediately...")
        do_cleanup()
        os._exit(0)

    try:
        signal.signal(signal.SIGINT, sigint_handler)
    except Exception as e:
        logger.debug("Could not register SIGINT handler: %s", e)

    server_cfg = app_config.backend_config.get("server", {})
    try:
        app.run(
            host=server_cfg.get("host", "0.0.0.0"),
            port=server_cfg.get("port", 42164),
        )
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt caught in main loop. Exiting...")
        do_cleanup()
        os._exit(0)

