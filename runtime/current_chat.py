"""Which chat the current turn belongs to.

A single place, imported by both the agent loop (which sets it) and the
tg_call tool (which reads it).

It lives in its own module on purpose: the tool modules are loaded by
file path (see tools/registry.py), so ``tools.tg_call`` imported normally
and the copy the registry loads are two different module objects. A
thread-local kept in either of them would not be seen by the other.

The value is per-thread: each turn runs in its own thread, so two users
talking at the same time never see each other's chat.
"""

import threading
from typing import Any, Optional

_state = threading.local()


def set_current_chat(chat_id: Any) -> None:
    """Remember which chat the current turn belongs to."""
    _state.chat_id = chat_id


def clear_current_chat() -> None:
    """Forget the current chat (called when the turn is over)."""
    try:
        del _state.chat_id
    except AttributeError:
        pass


def current_chat() -> Optional[Any]:
    """The chat of the current turn, if there is one."""
    return getattr(_state, "chat_id", None)
