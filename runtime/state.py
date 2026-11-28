"""Where the runtime keeps its mutable state.

Deliberately outside the project directory. The project is synced between
machines, and a state directory inside it gets overwritten by the other
machine's copy -- which wipes the session history, the proactive switches
and the access list under the running service's feet. The sync also
copies file permissions along, so the files can arrive read-only and
every write then fails silently.

Override with ``AISC_STATE_DIR`` (tests use this).
"""

import os


def state_dir() -> str:
    """The runtime's state directory, created on demand."""
    override = os.environ.get("AISC_STATE_DIR")
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser("~/.aisc/state")


def ensure_state_dir() -> str:
    """The state directory, created if it does not exist yet."""
    path = state_dir()
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path
