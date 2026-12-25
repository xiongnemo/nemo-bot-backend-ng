"""
Executor — two-tier worker pool for nemo-bot-backend-ng.

ProcessPoolExecutor  (plugin_pool):
    Runs sync plugin code in isolated worker processes.  Workers pre-load
    all plugins at fork/spawn time so subsequent calls are fast.

ThreadPoolExecutor  (dispatch_pool):
    Runs routing, agent loops, and delivery on the main process.  This
    keeps the Flask HTTP thread free (instant ACK) while still allowing
    the agent runner to call into the plugin pool synchronously.
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
import traceback
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor

logger = logging.getLogger(__name__)


# ======================================================================
# Functions that run INSIDE a worker process
# ======================================================================

def _init_plugin_worker():
    """Called once per worker process on startup — preloads all plugins."""
    try:
        import signal
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        except Exception:
            pass
        if hasattr(signal, "SIGBREAK"):
            try:
                signal.signal(signal.SIGBREAK, signal.SIG_IGN)
            except Exception:
                pass
        from store.database import Database
        from store.state_store import StateStore
        from store.system_control import SystemControl
        from runtime import context
        import hashlib

        db = Database()
        state_store = StateStore(db)
        context.db = db
        context.state_store = state_store
        context.system_control = SystemControl(state_store)

        from plugins import get_loaded_plugins
        loaded = get_loaded_plugins()
        for name, mod in loaded.items():
            if hasattr(mod, "__file__") and mod.__file__:
                try:
                    fp = mod.__file__
                    mtime = os.path.getmtime(fp)
                    with open(fp, "rb") as f:
                        sha1 = hashlib.sha1(f.read()).hexdigest()
                    _plugin_cache_meta[name] = {"mtime": mtime, "sha1": sha1}
                except Exception:
                    pass
        logger.info(
            "Worker %s: preloaded %d plugins (cached %d sha1)",
            os.getpid(), len(loaded), len(_plugin_cache_meta),
        )
    except Exception:
        logger.error("Worker init failed:\n%s", traceback.format_exc())


# Global cache for smart hot-reloading within the worker process
_plugin_cache_meta: dict[str, dict[str, float | str]] = {}

def _run_plugin_in_worker(
    message_dict: dict,
    plugin_name: str,
    plugin_config: dict,
) -> dict:
    """
    Execute a single plugin inside a worker process.

    Uses RecordingMessage so the plugin's reply()/send() calls are
    captured as Actions instead of hitting the network.
    Returns a serialisable dict that can cross the process boundary.
    """
    from core.recording_message import RecordingMessage
    import hashlib

    msg = RecordingMessage(message_dict)
    msg.request.command = plugin_name
    try:
        mod = importlib.import_module(f"plugins.{plugin_name}")
    except (ModuleNotFoundError, ImportError) as e:
        missing_mod = getattr(e, "name", None) or str(e)
        logger.error("!!!!!! %s 插件似乎缺少 %s module !!!!!!", plugin_name, missing_mod, exc_info=True)
        return {
            "ok": False,
            "actions": [],
            "payload": None,
            "error": f"Missing module: {missing_mod}",
            "config": plugin_config,
        }
    except Exception as e:
        logger.error("!!!!!! %s 插件导入失败 !!!!!!", plugin_name, exc_info=True)
        return {
            "ok": False,
            "actions": [],
            "payload": None,
            "error": str(e),
            "config": plugin_config,
        }

    # Smart hot-reloading based on mtime and sha1
    try:
        if hasattr(mod, "__file__") and mod.__file__:
            file_path = mod.__file__
            current_mtime = os.path.getmtime(file_path)
            
            cache = _plugin_cache_meta.get(plugin_name)
            if cache is None:
                # First time seen: record current hash
                with open(file_path, "rb") as f:
                    current_sha1 = hashlib.sha1(f.read()).hexdigest()
                _plugin_cache_meta[plugin_name] = {"mtime": current_mtime, "sha1": current_sha1}
            elif current_mtime > cache.get("mtime", 0):
                # mtime changed: check hash against previous
                with open(file_path, "rb") as f:
                    current_sha1 = hashlib.sha1(f.read()).hexdigest()
                if current_sha1 != cache.get("sha1"):
                    logger.info("Plugin %s has been hot-reloaded! (sha1: %s)", plugin_name, current_sha1[:8])
                    importlib.reload(mod)
                _plugin_cache_meta[plugin_name] = {"mtime": current_mtime, "sha1": current_sha1}
    except Exception as e:
        logger.warning("Failed to check hot-reload status for plugin %s: %s", plugin_name, e)
        # Fallback to unconditional reload if we can't check
        importlib.reload(mod)

    try:
        mod.bot_execute(msg, plugin_config)
        return {
            "ok": True,
            "actions": [a.to_dict() for a in msg.outbox],
            "payload": msg.payload,
            "error": "",
            "config": plugin_config,  # may have been mutated by the plugin
        }
    except Exception as e:
        traceback.print_exc()
        return {
            "ok": False,
            "actions": [],
            "payload": None,
            "error": f"{type(e).__name__}: {e}",
            "config": plugin_config,
        }


# ======================================================================
# Executor — the public API
# ======================================================================

class Executor:
    def __init__(
        self,
        plugin_workers: int | None = None,
        dispatch_workers: int = 8,
    ):
        pw = plugin_workers or max(2, os.cpu_count() or 2)
        logger.info(
            "Starting Executor: %d plugin workers, %d dispatch threads",
            pw, dispatch_workers,
        )
        self._plugin_workers = pw
        self.plugin_pool = ProcessPoolExecutor(
            max_workers=pw,
            initializer=_init_plugin_worker,
            max_tasks_per_child=200,
        )
        self.dispatch_pool = ThreadPoolExecutor(
            max_workers=dispatch_workers,
            thread_name_prefix="dispatch",
        )

    # ------------------------------------------------------------------
    # Plugin execution (process pool)
    # ------------------------------------------------------------------

    def _is_main_process_only(self, plugin_name: str) -> bool:
        """Check if a plugin requires execution in the main process (e.g. system management)."""
        try:
            from plugins import get_loaded_plugins
            mod = get_loaded_plugins().get(plugin_name)
            if mod is None and f"plugins.{plugin_name}" in sys.modules:
                mod = sys.modules[f"plugins.{plugin_name}"]
            if mod is None:
                mod = importlib.import_module(f"plugins.{plugin_name}")
            return bool(getattr(mod, "_main_process_only", False))
        except Exception:
            return False

    def submit_plugin(
        self,
        message_dict: dict,
        plugin_name: str,
        plugin_config: dict,
    ) -> Future:
        """Non-blocking: submit a plugin job to the process pool (or dispatch pool if main-process only)."""
        if self._is_main_process_only(plugin_name):
            return self.dispatch_pool.submit(
                _run_plugin_in_worker, message_dict, plugin_name, plugin_config,
            )
        return self.plugin_pool.submit(
            _run_plugin_in_worker, message_dict, plugin_name, plugin_config,
        )

    def run_plugin_sync(
        self,
        message_dict: dict,
        plugin_name: str,
        plugin_config: dict,
        timeout: float = 60.0,
    ) -> dict:
        """
        Blocking: execute a plugin and wait for the result.
        Used by the agent tool executor and command dispatcher.

        If the plugin specifies `_main_process_only = True`, it is executed
        directly in the current thread (main process) rather than dispatched
        across process boundaries, preserving singleton access (ruleset, tool_registry, etc.).
        """
        if self._is_main_process_only(plugin_name):
            return _run_plugin_in_worker(message_dict, plugin_name, plugin_config)

        future = self.submit_plugin(message_dict, plugin_name, plugin_config)
        return future.result(timeout=timeout)

    # ------------------------------------------------------------------
    # Dispatch (thread pool)
    # ------------------------------------------------------------------

    def submit_dispatch(self, fn, *args, **kwargs) -> Future:
        """Submit a function to the dispatch thread pool."""
        return self.dispatch_pool.submit(fn, *args, **kwargs)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def restart_plugin_pool(self):
        """Restart worker processes in the process pool so all workers reload fresh code."""
        old_pool = self.plugin_pool
        self.plugin_pool = ProcessPoolExecutor(
            max_workers=self._plugin_workers,
            initializer=_init_plugin_worker,
            max_tasks_per_child=200,
        )
        try:
            old_pool.shutdown(wait=False)
        except Exception as e:
            logger.warning("Error shutting down previous plugin pool: %s", e)
        logger.info("Plugin worker pool restarted successfully with %d workers.", self._plugin_workers)

    def shutdown(self, wait: bool = True):
        logger.info("Shutting down executor (wait=%s)...", wait)
        try:
            self.dispatch_pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            self.dispatch_pool.shutdown(wait=False)
        except Exception as e:
            logger.debug("Error shutting down dispatch pool: %s", e)

        try:
            if not wait:
                # Forcefully terminate all plugin worker child processes so they exit immediately
                for p in getattr(self.plugin_pool, "_processes", {}).values():
                    try:
                        p.terminate()
                    except Exception:
                        pass
            self.plugin_pool.shutdown(wait=wait, cancel_futures=True)
        except TypeError:
            self.plugin_pool.shutdown(wait=wait)
        except Exception as e:
            logger.debug("Error shutting down plugin pool: %s", e)

        logger.info("Executor shutdown complete.")
