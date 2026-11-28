"""Factory reset -- wipe the runtime's state when the service starts.

This is a prototype: restarting the service is a factory reset. Everything
the previous run learned is thrown away:

  * conversation history (``state/sessions/``)
  * the proactive reminder switches (``state/proactive.json``)
  * the Telegram update-id dedupe table (``state/dedupe.sqlite3``)

What is NOT touched: the email archive (read-only anyway), the KB index
(a cache of the archive, safe to rebuild) and the config file (the token
and the settings live there).

The Telegram-side chat history is a different matter entirely: Telegram
keeps that, and only the user can delete it. We never try.
"""

import os
import shutil
from typing import Any, Dict, List, Optional


def project_root() -> str:
    """The directory the code lives in."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def state_dir() -> str:
    """Where the runtime keeps its mutable state.

    Outside the project directory: the project is synced between
    machines, and a synced state directory gets overwritten (and made
    read-only) by the other machine's copy while the service runs.
    """
    from runtime.state import state_dir as _state_dir

    return _state_dir()


def _remove(path: str) -> bool:
    """Remove a file or directory, even a read-only one.

    The sync between the two machines copies the file permissions with
    it, so the sqlite file can arrive read-only -- and then the runtime
    cannot write to it. Making it writable first avoids the failure.
    """
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
            return True
        if os.path.exists(path) or os.path.islink(path):
            if not os.access(path, os.W_OK):
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
            os.remove(path)
            return True
    except OSError:
        return False
    return False


def factory_reset(root: Optional[str] = None) -> Dict[str, Any]:
    """Wipe the runtime state. Returns what was removed."""
    base = root or state_dir()
    removed: List[str] = []
    kept: List[str] = []

    # Conversation history: one directory per chat.
    sessions = os.path.join(base, "sessions")
    if os.path.isdir(sessions):
        for name in sorted(os.listdir(sessions)):
            if _remove(os.path.join(sessions, name)):
                removed.append("sessions/%s" % name)
    elif os.path.exists(sessions):
        if _remove(sessions):
            removed.append("sessions")

    # The proactive reminder switches -- back to "everybody off".
    proactive = os.path.join(base, "proactive.json")
    if os.path.exists(proactive):
        if _remove(proactive):
            removed.append("proactive.json")

    # Who passed the access gate and who is banned -- back to "nobody has
    # been let in yet". The code itself lives in the code and is not part
    # of the state, so it survives the reset.
    for name in ("access.json", "access.json.tmp"):
        candidate = os.path.join(base, name)
        if os.path.exists(candidate):
            if _remove(candidate):
                removed.append(name)

    # The update-id dedupe table: a fresh service should not skip updates
    # it has never seen.
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        if name.endswith(".sqlite3") and "update" in name:
            if _remove(os.path.join(base, name)):
                removed.append(name)

    # The KB index is a cache of the archive -- keep it, rebuilding costs
    # time and the archive has not changed.
    kept.append("kb_index (cache of the archive, kept)")

    return {
        "state_dir": base,
        "removed": removed,
        "kept": kept,
    }
