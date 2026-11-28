"""Proactive reminder state -- per-user toggle for the /proactive command.

Each chat_id can independently turn the proactive reminder on or off. The
list of enabled chats lives in one small JSON file so it survives restarts
and can be inspected by hand.

Why a separate file and not the session meta: the session meta belongs to
the conversation, this belongs to the scheduler. Keeping them apart means a
session reset (or a per-chat wipe) does not silently disable somebody's
reminder.
"""

import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

# The archive and this whole machine run on Hong Kong time.
_TZ = timezone(timedelta(hours=8))

from runtime.state import ensure_state_dir as _ensure_state_dir

DEFAULT_STATE_PATH = os.path.join(_ensure_state_dir(), "proactive.json")

# How often the reminder thread wakes up, in seconds.
DEFAULT_INTERVAL_SECONDS = 120

# The prompt handed to the agent on each wake-up.
DEFAULT_TASK = "Summarize the emails from the past 1 day."


def state_path() -> str:
    """Path of the proactive state file."""
    override = os.environ.get("AISC_PROACTIVE_STATE")
    if override:
        return os.path.expanduser(override)
    return DEFAULT_STATE_PATH


def _now_iso() -> str:
    return datetime.now(_TZ).isoformat()


class ProactiveStore(object):
    """Which chats have the proactive reminder switched on.

    Thread-safe: the webhook thread toggles while the reminder thread reads.
    """

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or state_path()
        # Reentrant: toggle()/set_enabled() hold the lock and then call
        # _load(), which takes it again. A plain Lock would deadlock there.
        self._lock = threading.RLock()
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_mtime: Optional[float] = None

    # -- persistence ------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        with self._lock:
            try:
                mtime = os.path.getmtime(self.path)
            except OSError:
                mtime = None
            if self._cache is not None and mtime == self._cache_mtime:
                return self._cache
            data: Dict[str, Any] = {}
            if mtime is not None:
                try:
                    with open(self.path, "r", encoding="utf-8") as handle:
                        raw = json.load(handle)
                    if isinstance(raw, dict):
                        data = raw
                except (OSError, ValueError):
                    # A broken file must not kill the service. Start over.
                    data = {}
            self._cache = data
            self._cache_mtime = mtime
            return data

    def _save(self, data: Dict[str, Any]) -> None:
        directory = os.path.dirname(self.path)
        if directory and not os.path.isdir(directory):
            try:
                os.makedirs(directory)
            except OSError:
                pass
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)
        self._cache = data
        try:
            self._cache_mtime = os.path.getmtime(self.path)
        except OSError:
            self._cache_mtime = None

    # -- api ---------------------------------------------------------------
    def is_enabled(self, chat_id: Any) -> bool:
        """Is the reminder on for this chat?"""
        data = self._load()
        entry = data.get(str(chat_id))
        return bool(entry and entry.get("enabled"))

    def enabled_chats(self) -> List[Any]:
        """Every chat_id that currently has the reminder on."""
        data = self._load()
        out: List[Any] = []
        for key, entry in data.items():
            if not isinstance(entry, dict):
                continue
            if not entry.get("enabled"):
                continue
            try:
                out.append(int(key))
            except (TypeError, ValueError):
                continue
        return sorted(out)

    def toggle(self, chat_id: Any) -> bool:
        """Flip the switch. Returns the new state (True = now on)."""
        key = str(chat_id)
        with self._lock:
            data = self._load()
            entry = data.get(key)
            if not isinstance(entry, dict):
                entry = {}
            new_state = not bool(entry.get("enabled"))
            entry["enabled"] = new_state
            entry["at"] = _now_iso()
            data[key] = entry
            self._save(data)
        return new_state

    def set_enabled(self, chat_id: Any, enabled: bool) -> None:
        """Force the switch to a state (no toggle)."""
        key = str(chat_id)
        with self._lock:
            data = self._load()
            entry = data.get(key)
            if not isinstance(entry, dict):
                entry = {}
            entry["enabled"] = bool(enabled)
            entry["at"] = _now_iso()
            data[key] = entry
            self._save(data)


_STORE: Optional[ProactiveStore] = None
_STORE_LOCK = threading.Lock()


def get_store() -> ProactiveStore:
    """The process-wide store."""
    global _STORE
    with _STORE_LOCK:
        if _STORE is None:
            _STORE = ProactiveStore()
        return _STORE


# --------------------------------------------------------------------------
# The reminder thread
# --------------------------------------------------------------------------
class ReminderThread(object):
    """Wakes up on a fixed interval and runs one agent turn per enabled chat.

    The thread lives inside the runtime process: the runtime is started by
    hand and stays up until the machine reboots, so the reminders keep
    coming for as long as it is alive.

    Each wake-up is independent -- one chat failing must not stop the
    others, and must not kill the thread.
    """

    def __init__(
        self,
        agent: Any,
        store: Optional[ProactiveStore] = None,
        interval: int = DEFAULT_INTERVAL_SECONDS,
        task: str = DEFAULT_TASK,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self.agent = agent
        self.store = store or get_store()
        self.interval = int(interval)
        self.task = task
        self.stop_event = stop_event or threading.Event()
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            return
        self.thread = threading.Thread(
            target=self._run, name="aisc-proactive", daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def tick(self) -> List[Any]:
        """Run one round for every enabled chat. Returns the chat ids done.

        Exposed separately from the loop so it can be tested without
        waiting for the clock.
        """
        done: List[Any] = []
        for chat_id in self.store.enabled_chats():
            if self.stop_event.is_set():
                break
            try:
                self.agent.run_turn(chat_id, self.task)
                done.append(chat_id)
            except Exception as exc:  # noqa: BLE001 -- one chat must not kill the loop
                _log("proactive turn failed for chat %s: %s: %s"
                      % (chat_id, type(exc).__name__, exc))
        return done

    def _run(self) -> None:
        _log("proactive reminder thread started (every %ds, task=%r)"
             % (self.interval, self.task))
        while not self.stop_event.is_set():
            # Wait first: a tick at startup would fire before the user had
            # a chance to switch anything on.
            if self.stop_event.wait(self.interval):
                break
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 -- keep the thread alive
                _log("proactive tick failed: %s: %s" % (type(exc).__name__, exc))
        _log("proactive reminder thread stopped")


def _log(message: str) -> None:
    """Log to stderr.

    Deliberately independent of the runtime server's logger: the reminder
    thread must keep working even if that module changes shape, and a
    failed import here must not take the thread down.
    """
    try:
        sys.stderr.write("[proactive] %s\n" % message)
        sys.stderr.flush()
    except Exception:
        pass

