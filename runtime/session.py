"""Per-chat session storage, locking and global concurrency control.

Layout under ``state/sessions/``:

* ``<key>.jsonl``      -- one JSON record per message
* ``<key>.meta.json``  -- identity, last activity, turn count

``<key>`` is derived from the Telegram ``chat_id``.  Chat ids can be negative
(supergroups look like ``-1001234567890``) and may in principle contain
characters that are illegal in a filename, so the raw id is sanitised and a
short hash of the original is appended to keep distinct ids distinct.
"""

import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from runtime import config

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SESSIONS_DIR = os.path.join(PROJECT_ROOT, "state", "sessions")

_SAFE_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


def session_key(chat_id: Any) -> str:
    """Filesystem-safe key for a chat id.

    Negative ids (``-1001234``) are kept readable; anything else that is not
    ``[A-Za-z0-9_.-]`` becomes ``_``.  A hash suffix guarantees that two
    different ids can never share a file even after sanitising.
    """
    raw = str(chat_id)
    safe = _SAFE_CHARS.sub("_", raw)
    safe = safe.strip(".") or "chat"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return "%s.%s" % (safe, digest)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


class ConcurrencyGate:
    """A counting semaphore with the semantics we need: N active, rest queue."""

    def __init__(self, max_concurrency: int) -> None:
        self.max_concurrency = max(1, int(max_concurrency))
        self._condition = threading.Condition(threading.Lock())
        self._active = 0
        self._peak = 0

    def acquire(self) -> None:
        with self._condition:
            while self._active >= self.max_concurrency:
                self._condition.wait()
            self._active += 1
            if self._active > self._peak:
                self._peak = self._active

    def release(self) -> None:
        with self._condition:
            if self._active > 0:
                self._active -= 1
            self._condition.notify_all()

    @property
    def active(self) -> int:
        with self._condition:
            return self._active

    @property
    def peak(self) -> int:
        with self._condition:
            return self._peak


class SessionStore:
    """Reads/writes session history and hands out per-chat locks.

    Locking order is always *chat lock -> global gate*.  A thread waiting for
    the global slot still holds only its own chat lock, and a running thread
    never waits for a chat lock, so the two can not deadlock.
    """

    def __init__(
        self,
        sessions_dir: Optional[str] = None,
        max_concurrency: Optional[int] = None,
        session_turns: Optional[int] = None,
    ) -> None:
        self.sessions_dir = sessions_dir or DEFAULT_SESSIONS_DIR
        self.gate = ConcurrencyGate(
            max_concurrency
            if max_concurrency is not None
            else config.get_int("AISC_MAX_CONCURRENCY", 4)
        )
        self.session_turns = (
            session_turns
            if session_turns is not None
            else config.get_int("AISC_SESSION_TURNS", 12)
        )
        self._locks: Dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        try:
            os.makedirs(self.sessions_dir, exist_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------------ paths

    def paths(self, chat_id: Any) -> Tuple[str, str]:
        """Return ``(jsonl_path, meta_path)`` for a chat id."""
        key = session_key(chat_id)
        base = os.path.join(self.sessions_dir, key)
        return base + ".jsonl", base + ".meta.json"

    # ------------------------------------------------------------------ locks

    def chat_lock(self, chat_id: Any) -> threading.Lock:
        """The per-chat lock; the same chat always gets the same lock object."""
        key = session_key(chat_id)
        with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def acquire(self, chat_id: Any) -> None:
        """Take the chat lock and a global slot (blocking until both are free)."""
        self.chat_lock(chat_id).acquire()
        try:
            self.gate.acquire()
        except BaseException:
            self.chat_lock(chat_id).release()
            raise

    def release(self, chat_id: Any) -> None:
        """Give back the global slot and the chat lock."""
        self.gate.release()
        self.chat_lock(chat_id).release()

    def turn_context(self, chat_id: Any):
        """Context manager: chat lock + global slot for the duration of a turn."""
        store = self

        class _Context(object):
            def __enter__(self) -> "SessionStore":
                store.acquire(chat_id)
                return store

            def __exit__(self, exc_type, exc_value, traceback) -> bool:
                store.release(chat_id)
                return False

        return _Context()

    # ------------------------------------------------------------------- data

    def append_message(
        self,
        chat_id: Any,
        role: str,
        content: Any,
        round_index: Optional[int] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Append one message record to the chat's jsonl and update meta."""
        jsonl_path, meta_path = self.paths(chat_id)
        record: Dict[str, Any] = {
            "role": role,
            "content": content,
            "ts": _now_iso(),
        }
        if round_index is not None:
            record["round"] = round_index
        if extra:
            record.update(extra)

        try:
            os.makedirs(os.path.dirname(jsonl_path), exist_ok=True)
            with open(jsonl_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            # The file may have arrived read-only from the other machine.
            # Make it writable and try once more.
            try:
                os.chmod(jsonl_path, 0o600)
                with open(jsonl_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                # Losing one history line must not kill the turn.
                pass

        meta = self.read_meta(chat_id)
        meta["last_active"] = record["ts"]
        meta["messages"] = int(meta.get("messages", 0)) + 1
        if round_index is not None:
            # "turns" is the round count (a round = one user message plus the
            # assistant messages answering it), not the record count.
            meta["round"] = round_index
            meta["turns"] = max(int(meta.get("turns", 0)), round_index)
        self.write_meta(chat_id, meta)
        return record

    def read_messages(self, chat_id: Any) -> List[Dict[str, Any]]:
        """All stored messages of a chat, oldest first; unreadable lines skipped."""
        jsonl_path, _ = self.paths(chat_id)
        messages: List[Dict[str, Any]] = []
        try:
            with open(jsonl_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict):
                        messages.append(item)
        except OSError:
            return []
        return messages

    def read_rounds(self, chat_id: Any, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """The most recent N rounds of history, oldest first.

        A *round* is one user message plus the assistant messages that answer
        it; the round index is stored on each record.
        """
        messages = self.read_messages(chat_id)
        if not messages:
            return []
        if limit is None:
            limit = self.session_turns
        limit = max(0, int(limit))
        if limit == 0:
            return []

        indices = sorted(
            set(
                item.get("round")
                for item in messages
                if isinstance(item.get("round"), int)
            )
        )
        if not indices:
            return messages[-limit:]
        keep_from = indices[-limit] if len(indices) > limit else indices[0]
        return [
            item for item in messages if isinstance(item.get("round"), int) and item["round"] >= keep_from
        ]

    def history_for_model(self, chat_id: Any, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """History shaped for the Anthropic messages array.

        Tool activity is stored the way the API wants it back: an
        assistant message whose content is a list of ``tool_use`` blocks,
        followed by a user message whose content is a list of
        ``tool_result`` blocks. So the stored records go straight back
        into the messages array without any rewriting.
        """
        history: List[Dict[str, Any]] = []
        for item in self.read_rounds(chat_id, limit):
            role = item.get("role")
            content = item.get("content")
            if role not in ("user", "assistant") or content is None:
                continue
            if isinstance(content, str):
                history.append({"role": role, "content": content})
            elif isinstance(content, list):
                # tool_use / tool_result blocks -- pass them through as is
                history.append({"role": role, "content": content})
        return history

    def read_meta(self, chat_id: Any) -> Dict[str, Any]:
        """Meta info of a chat; a fresh dict when nothing is stored yet."""
        _, meta_path = self.paths(chat_id)
        meta: Dict[str, Any] = {
            "chat_id": str(chat_id),
            "created": _now_iso(),
            "last_active": None,
            "turns": 0,
            "messages": 0,
            "round": 0,
        }
        try:
            with open(meta_path, "r", encoding="utf-8") as handle:
                stored = json.load(handle)
            if isinstance(stored, dict):
                meta.update(stored)
        except (OSError, ValueError):
            pass
        return meta

    def write_meta(self, chat_id: Any, meta: Dict[str, Any]) -> None:
        """Persist meta info atomically (write to tmp then rename)."""
        _, meta_path = self.paths(chat_id)
        try:
            os.makedirs(os.path.dirname(meta_path), exist_ok=True)
            tmp_path = meta_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(meta, handle, ensure_ascii=False, indent=2)
            os.replace(tmp_path, meta_path)
        except OSError:
            pass
