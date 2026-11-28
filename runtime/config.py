"""Configuration loading for the AISC runtime.

Order of precedence: environment variables first, then ``~/.aisc/config.json``.
No secret ever has a hardcoded fallback value here -- a missing key simply
returns the caller's default (usually ``None``).

The config file is a flat JSON object.  Keys may be written in either the
canonical UPPER_SNAKE form (``AISC_MAX_CONCURRENCY``) or its lower-case
equivalent (``aisc_max_concurrency``).  A couple of nested sections are also
accepted for convenience (``{"google": {"endpoint": ..., "secret": ...}}``).
"""

import json
import os
from typing import Any, Dict, List, Optional

# Defaults for non-secret knobs.  Secrets (API key, bot token, google secret)
# intentionally have no default -- callers must supply them explicitly.
DEFAULTS: Dict[str, Any] = {
    "AISC_MODEL": "deepseek-flash",
    "AISC_ARCHIVE_DIR": "~/innovative/email_dataset",
    "AISC_SESSION_TURNS": 12,
    "AISC_HOST": "0.0.0.0",
    "AISC_PORT": 8788,
    "AISC_MAX_CONCURRENCY": 4,
    "AISC_TOOL_TIMEOUT": 60,
    "AISC_LOOP_TIMEOUT": 120,
    "AISC_MAX_TOOL_CALLS": 8,
    "AISC_LOG_FILE": None,
    # The relay this runtime talks to. Deliberately separate from
    # ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN, which belong to the
    # machine's Claude Code setup and point at a local shim.
    "AISC_LLM_BASE_URL": "ai.gagamin.com",
    # Where the relay key comes from when it is not in the config file.
    "AISC_LLM_API_KEY_ENV": "GAGAMIN_RELAY_KEY",
    # ---------------------------------------------------------------- web
    # The web channel (Task3).  The Telegram side is untouched: the access
    # code still guards the bot, the web page has no gate at all.
    "AISC_WEB_ENABLED": 1,
    # The merged archive: the recent mails plus a link to the read-only
    # 800.  AISC_ARCHIVE_DIR above still points at the read-only archive
    # on purpose -- that is the anchor the Task2 regression is pinned to.
    # A deployment that wants the recent mails points AISC_ARCHIVE_DIR at
    # this directory.
    "AISC_RECENT_ARCHIVE_DIR": os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "archive"
    ),
    # The web sessions live outside the Telegram sessions on purpose: the
    # service wipes state/sessions on every restart, and a reviewer's
    # transcript has to survive that.
    "AISC_WEB_SESSIONS_DIR": os.path.join(
        os.path.expanduser("~"), ".aisc", "state", "web_sessions"
    ),
    "AISC_WEB_SESSION_TTL_SECONDS": 86400,
    "AISC_WEB_RATE_PER_SESSION_PER_MIN": 6,
    "AISC_WEB_RATE_GLOBAL_PER_MIN": 30,
    # The review window.  Empty means "always open"; a broken value is
    # logged and treated as open rather than taking the page down.
    "AISC_REVIEW_WINDOW_START": None,
    "AISC_REVIEW_WINDOW_END": None,
    # The old reminder thread.  1 keeps the Task2 behaviour exactly as it
    # was; the new push scheduler turns this off when it takes over.
    "AISC_PROACTIVE_ENABLED": 1,
    # ---------------------------------------------------- push + calendar
    # B-lite calendar backend (D3): local JSON only, never an outbound call.
    "AISC_CALENDAR_DIR": os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "state", "calendar"
    ),
    # The push ledger and the watcher's byte offsets.  Kept inside the
    # project tree on purpose: this build is not allowed to write outside
    # the runtime directory.
    "AISC_PUSH_DIR": os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "state", "push"
    ),
    # The archive the scheduler watches.  This is the "recent days" archive
    # built by bin/make_recent_archive.py, not the read-only 800-mail corpus.
    "AISC_PUSH_ARCHIVE_DIR": os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "state", "archive"
    ),
    # Off by default: the Telegram reminder thread keeps its Task2 behaviour
    # unless a deployment deliberately switches the new scheduler on.
    "AISC_PUSH_ENABLED": 0,
    "AISC_PUSH_POLL_SECONDS": 30,
    "AISC_PUSH_URGENT_DEADLINE_DAYS": 14,
    "AISC_PUSH_DIGEST_HOUR": 9,
    "AISC_PUSH_WEEKLY_DOW": 1,
    "AISC_PUSH_WEEKLY_HOUR": 9,
    "AISC_PUSH_MAX_INSTANT_PER_DAY": 0,
    # The model fallback is a seam for experiments; the demo keeps it off
    # so the ledger stays reproducible.
    "AISC_PUSH_MODEL_FALLBACK": 0,
    # Comma-separated exact domains allowed to reach urgent.  Empty means
    # "the .edu domains of non-marketing senders in the recent archive".
    # The exact domains allowed to reach urgent.  This is an explicit,
    # human-maintained allowlist; it is never derived from the inbox
    # (D-08).  ``example.edu`` is the synthetic demo corpus's own domain;
    # a real deployment must replace it with its own domains.
    "AISC_TRUSTED_DOMAINS": "example.edu",
    # "strict" strips every source id that is not in this turn's hits.
    "AISC_CITATION_MODE": "strict",
}

# Some keys exist under two names (the contract kept a legacy name alive).
# The first name is the current one, the second is the fallback.
FALLBACK_KEYS: Dict[str, str] = {
    "AISC_TG_BOT_TOKEN": "TELEGRAM_BOT_TOKEN",
}

# Keys where the two names must stay independent: the model wants to know
# whether an api key *and* a bearer token were both supplied, so the fallback
# must not silently copy one into the other.
NO_FALLBACK_KEYS = frozenset(["AISC_LLM_API_KEY"])

# Config-file aliases: nested section -> flat key.
_SECTION_ALIASES: Dict[str, Dict[str, str]] = {
    "google": {
        "endpoint": "AISC_GOOGLE_ENDPOINT",
        "secret": "AISC_GOOGLE_SECRET",
    },
    "telegram": {
        "bot_token": "AISC_TG_BOT_TOKEN",
        "default_chat_id": "TELEGRAM_DEFAULT_CHAT_ID",
    },
    "aisc": {
        "model": "AISC_MODEL",
        "host": "AISC_HOST",
        "port": "AISC_PORT",
        "max_concurrency": "AISC_MAX_CONCURRENCY",
        "session_turns": "AISC_SESSION_TURNS",
        "llm_base_url": "AISC_LLM_BASE_URL",
        "llm_api_key": "AISC_LLM_API_KEY",
    },
}

# Keys whose value must never be printed anywhere (logging, error messages).
SECRET_KEYS = frozenset(
    [
        "AISC_LLM_API_KEY",
        "AISC_TG_BOT_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "AISC_GOOGLE_SECRET",
    ]
)

_file_cache: Dict[str, Any] = {}
_cache_path: Optional[str] = None
_cache_mtime: Optional[float] = None


def config_path() -> str:
    """Path of the JSON config file.

    Order: ``AISC_CONFIG_PATH`` override, then the config file sitting next
    to the code (it travels with the project when the project is synced to
    another machine), then ``~/.aisc/config.json``.

    The project-local file wins over the home one because it is the one that
    gets deployed; the home one is a fallback for ad-hoc local runs.
    """
    override = os.environ.get("AISC_CONFIG_PATH")
    if override:
        return os.path.expanduser(override)

    project_local = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json"
    )
    if os.path.exists(project_local):
        return project_local

    return os.path.expanduser("~/.aisc/config.json")


def _load_file() -> Dict[str, Any]:
    """Read the config file, cached by (path, mtime) so edits are picked up."""
    global _cache_path, _cache_mtime, _file_cache
    path = config_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    if path == _cache_path and mtime == _cache_mtime:
        return _file_cache

    data: Dict[str, Any] = {}
    if mtime is not None:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
            if isinstance(raw, dict):
                data = dict(raw)
        except (OSError, ValueError):
            # A broken config file must not take the service down; env vars
            # still work and missing keys fall back to defaults.
            data = {}

    flat: Dict[str, Any] = {}
    for key, value in data.items():
        flat[key] = value
        flat.setdefault(str(key).lower(), value)
    for section, mapping in _SECTION_ALIASES.items():
        nested = data.get(section)
        if isinstance(nested, dict):
            for sub_key, flat_key in mapping.items():
                if sub_key in nested:
                    flat.setdefault(flat_key, nested[sub_key])

    _file_cache = flat
    _cache_path = path
    _cache_mtime = mtime
    return flat


def _raw_lookup(key: str) -> Optional[Any]:
    """Look a single key up in the environment, then in the config file."""
    env_value = os.environ.get(key)
    if env_value is not None and env_value != "":
        return env_value

    flat = _load_file()
    if key in flat and flat[key] is not None and flat[key] != "":
        return flat[key]
    lower = key.lower()
    if lower in flat and flat[lower] is not None and flat[lower] != "":
        return flat[lower]
    return None


def get_from_file(key: str) -> Optional[Any]:
    """Look a key up in the config file only -- never the environment.

    Used for the bot token: it lives in the config file next to the code
    so that the service behaves identically on every machine it is
    deployed to. Reading the environment as well would make the behaviour
    depend on whether that machine happens to export the variable.
    """
    flat = _load_file()
    if key in flat and flat[key] is not None and flat[key] != "":
        return flat[key]
    lower = key.lower()
    if lower in flat and flat[lower] is not None and flat[lower] != "":
        return flat[lower]
    return None


_UNSET = object()


def get(key: str, default: Any = _UNSET) -> Optional[Any]:
    """Return a config value.

    Precedence: environment variable -> config file -> module default
    (the contract's default column) -> caller-supplied ``default``.

    The module default wins over the caller's ``default`` on purpose: the
    defaults table is the contract, and a caller passing a different value
    for a documented key is a bug that should not silently take effect.
    The caller's ``default`` only matters for keys nobody documented.

    Keys listed in :data:`FALLBACK_KEYS` fall back to their legacy name
    (e.g. ``AISC_TG_BOT_TOKEN`` -> ``TELEGRAM_BOT_TOKEN``) when the primary
    name is unset.
    """
    value = _raw_lookup(key)
    if value is not None:
        return value

    if key not in NO_FALLBACK_KEYS:
        legacy = FALLBACK_KEYS.get(key)
        if legacy:
            legacy_value = _raw_lookup(legacy)
            if legacy_value is not None:
                return legacy_value

    if key in DEFAULTS:
        return DEFAULTS[key]
    if default is not _UNSET:
        return default
    return None


def get_first(keys: List[str], default: Any = _UNSET) -> Optional[Any]:
    """Return the first non-empty value among several config keys."""
    for key in keys:
        value = get(key)
        if value is not None and value != "":
            return value
    if default is not _UNSET:
        return default
    return None


def get_int(key: str, default: int) -> int:
    """Config value coerced to int; falls back to ``default`` on garbage."""
    value = get(key)
    if value is None:
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def get_float(key: str, default: float) -> float:
    """Config value coerced to float; falls back to ``default`` on garbage."""
    value = get(key)
    if value is None:
        return default
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def get_bool(key: str, default: bool) -> bool:
    """Config value coerced to bool (``1/true/yes/on`` are true)."""
    value = get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def all_items() -> Dict[str, Any]:
    """Merged view of the config (env wins).  Secrets are masked."""
    merged: Dict[str, Any] = {}
    flat = _load_file()
    for key in list(flat.keys()):
        merged[key] = flat[key]
    for key, value in DEFAULTS.items():
        merged.setdefault(key, value)
    for key in list(merged.keys()):
        merged[key] = get(key, merged.get(key))
    for key in SECRET_KEYS:
        if key in merged and merged[key]:
            merged[key] = "***"
    return merged


def invalidate_cache() -> None:
    """Force the next read to re-parse the config file."""
    global _cache_path, _cache_mtime
    _cache_path = None
    _cache_mtime = None
    _file_cache.clear()
