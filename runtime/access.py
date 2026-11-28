"""Access code gate.

A bot that anyone can find is a bot that anyone can spend your model
credits on. The gate is a shared code: a chat that has not proved it
knows the code gets asked for it, and only a chat that answered
correctly is allowed to talk to the model.

The code itself is not stored in the source tree: it comes from
``AISC_ACCESS_CODE`` or, when that variable is absent, is generated once
per process and printed once to stderr.  The lists of who passed and who
is banned live in the state directory, so a restart wipes them (this is a
prototype: a restart is a factory reset).

The exchange with the gate never reaches the model. The model only ever
sees the first real message the user sent.
"""

import json
import os
import secrets
import sys
import threading
from typing import Any, Dict, List, Optional

# The shared code never lives in the source tree.  A deployment pins it with
# AISC_ACCESS_CODE; when that variable is absent this process generates a
# fresh six-digit code on first use and prints it once to stderr, so a
# restart cannot silently reuse a code that was committed by accident.
_RUNTIME_CODE: Optional[str] = None
_RUNTIME_CODE_LOCK = threading.Lock()

# How many wrong answers before a chat is banned.
MAX_FAILURES = 3

# What the bot says.
PROMPT_FOR_CODE = "Your access code?"
WRONG_CODE = "Access code incorrect. Please try again."
BANNED = "Sorry, You have been banned."

# Sent after the code is accepted when there is no held-back question
# (the user opened with /start instead of asking something).
WELCOME = "Access granted. Ask me anything about your inbox."


def state_path() -> str:
    """Where the approved/banned lists live."""
    override = os.environ.get("AISC_ACCESS_STATE")
    if override:
        return os.path.expanduser(override)
    from runtime.state import ensure_state_dir

    return os.path.join(ensure_state_dir(), "access.json")


class AccessGate(object):
    """Who has passed the gate, and who is banned.

    Thread-safe: several chats can be talking at once.
    """

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or state_path()
        self._lock = threading.Lock()

    # -- persistence ------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {"approved": [], "banned": [], "failures": {}, "pending": {}, "asking": []}

    def _save(self, data: Dict[str, Any]) -> None:
        directory = os.path.dirname(self.path)
        try:
            if directory:
                os.makedirs(directory, exist_ok=True)
        except OSError:
            pass
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            pass

    # -- the first message, held back until the code is right --------------
    def mark_asking(self, chat_id: Any) -> None:
        """Remember that this chat has been asked for the code."""
        with self._lock:
            data = self._load()
            asking = [str(x) for x in data.get("asking", [])]
            if str(chat_id) not in asking:
                asking.append(str(chat_id))
            data["asking"] = asking
            self._save(data)

    def is_asking(self, chat_id: Any) -> bool:
        """Has this chat already been asked for the code?"""
        data = self._load()
        return str(chat_id) in set(str(x) for x in data.get("asking", []))

    def clear_asking(self, chat_id: Any) -> None:
        """Forget that we asked (the chat is approved now)."""
        with self._lock:
            data = self._load()
            data["asking"] = [str(x) for x in data.get("asking", [])
                              if str(x) != str(chat_id)]
            self._save(data)

    def set_pending(self, chat_id: Any, message: str) -> None:
        """Remember the first message of a chat.

        It is held back while the access code is being asked for, and
        handed to the model once the chat has passed the gate -- so the
        model sees the user's real first message and nothing of the
        code exchange.
        """
        with self._lock:
            data = self._load()
            pending = dict(data.get("pending", {}))
            pending[str(chat_id)] = str(message)
            data["pending"] = pending
            self._save(data)

    def take_pending(self, chat_id: Any) -> Optional[str]:
        """Get the held-back first message and forget it."""
        with self._lock:
            data = self._load()
            pending = dict(data.get("pending", {}))
            message = pending.pop(str(chat_id), None)
            if message is not None:
                data["pending"] = pending
                self._save(data)
            return message

    # -- api ---------------------------------------------------------------
    def is_approved(self, chat_id: Any) -> bool:
        """Has this chat passed the gate?"""
        data = self._load()
        return str(chat_id) in set(str(x) for x in data.get("approved", []))

    def is_banned(self, chat_id: Any) -> bool:
        """Is this chat banned?"""
        data = self._load()
        return str(chat_id) in set(str(x) for x in data.get("banned", []))

    def approve(self, chat_id: Any) -> None:
        """Let this chat through from now on."""
        with self._lock:
            data = self._load()
            approved = [str(x) for x in data.get("approved", [])]
            if str(chat_id) not in approved:
                approved.append(str(chat_id))
            data["approved"] = approved
            # A chat that passed is no longer banned, and its failures
            # do not count any more.
            data["banned"] = [str(x) for x in data.get("banned", [])
                              if str(x) != str(chat_id)]
            failures = dict(data.get("failures", {}))
            failures.pop(str(chat_id), None)
            data["failures"] = failures
            data["asking"] = [str(x) for x in data.get("asking", [])
                              if str(x) != str(chat_id)]
            self._save(data)

    def ban(self, chat_id: Any) -> None:
        """Never let this chat through again."""
        with self._lock:
            data = self._load()
            banned = [str(x) for x in data.get("banned", [])]
            if str(chat_id) not in banned:
                banned.append(str(chat_id))
            data["banned"] = banned
            self._save(data)

    def record_failure(self, chat_id: Any) -> int:
        """Count a wrong code. Returns how many wrong answers so far."""
        with self._lock:
            data = self._load()
            failures = dict(data.get("failures", {}))
            key = str(chat_id)
            count = int(failures.get(key, 0)) + 1
            failures[key] = count
            data["failures"] = failures
            self._save(data)
            return count

    def clear_failures(self, chat_id: Any) -> None:
        """Forget the wrong answers of this chat."""
        with self._lock:
            data = self._load()
            failures = dict(data.get("failures", {}))
            failures.pop(str(chat_id), None)
            data["failures"] = failures
            data["asking"] = [str(x) for x in data.get("asking", [])
                              if str(x) != str(chat_id)]
            self._save(data)


def current_code() -> str:
    """The code this process expects.

    ``AISC_ACCESS_CODE`` wins when set.  Otherwise the code is generated
    once per process with ``secrets`` and announced on stderr; it is never
    written into the source tree or into the state directory.  Existing
    callers read the module attribute ``ACCESS_CODE``; the module-level
    ``__getattr__`` below maps that name onto this function so no plaintext
    value has to exist at import time.
    """
    global _RUNTIME_CODE
    explicit = os.environ.get("AISC_ACCESS_CODE", "").strip()
    if explicit:
        return explicit
    with _RUNTIME_CODE_LOCK:
        if _RUNTIME_CODE is None:
            _RUNTIME_CODE = "%06d" % secrets.randbelow(1000000)
            try:
                sys.stderr.write(
                    "[aisc] access code generated for this process: %s "
                    "(set AISC_ACCESS_CODE to pin it)\n" % _RUNTIME_CODE
                )
                sys.stderr.flush()
            except Exception:  # noqa: BLE001 -- a log failure must not matter
                pass
        return _RUNTIME_CODE


def __getattr__(name: str) -> Any:
    if name == "ACCESS_CODE":
        return current_code()
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def check_code(text: str, code: Optional[str] = None) -> bool:
    """Is this the access code? Surrounding whitespace is ignored."""
    expected = code if code is not None else current_code()
    return str(text or "").strip() == str(expected)


_GATE: Optional[AccessGate] = None
_GATE_LOCK = threading.Lock()


def get_gate() -> AccessGate:
    """The process-wide gate."""
    global _GATE
    with _GATE_LOCK:
        if _GATE is None:
            _GATE = AccessGate()
        return _GATE
