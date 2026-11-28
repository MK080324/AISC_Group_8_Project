"""Tool registry: Anthropic tool schemas + dispatch for the three runtime tools.

The implementations live in sibling modules owned by other people:

* ``kb_call.py``        (A)  -- knowledge base search
* ``google_bridge.py``  (A)  -- external data bridge
* ``tg_call.py``        (C)  -- Telegram outbound

Those modules are loaded lazily and defensively: if one is missing or broken
the registry still loads and ``dispatch`` returns a short "tool not installed"
text instead of raising, so the service stays up.

Nothing here hardcodes a credential -- every secret comes from
:mod:`runtime.config`.
"""

import copy
import inspect
import os
import sys
from typing import Any, Callable, Dict, List, Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.join(PROJECT_ROOT, "tools")
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Module name -> tool name.  The tool names are fixed by the contract and must
# not be renamed.
TOOL_MODULES: Dict[str, str] = {
    "kb_call": "kb_call",
    "google_bridge": "google_bridge",
    "tg_call": "tg_call",
}

# Tool name -> the module-level function names we accept as the entry point.
# The owning team may expose any of them; we try in order.
_ENTRY_CANDIDATES = ("main", "run", "call", "dispatch", "handle")

_loaded_modules: Dict[str, Any] = {}
_failed_modules: Dict[str, str] = {}

# ---------------------------------------------------------------- schemas


def _schema(
    name: str,
    description: str,
    properties: Dict[str, Any],
    required: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(required or []),
        },
    }


KB_CALL_SCHEMA = _schema(
    "kb_call",
    "Keyword search over the local mail/document archive. Returns the "
    "retrieved material as plain text, to answer questions about past "
    "emails, correspondence and archived files."
    " days limits to the last N days, source filters by mail source, tag "
    "filters by label, limit caps the number of results.",
    {
        "query": {
            "type": "string",
            "description": "Search keywords, separated by spaces.",
        },
        "days": {
            "type": "integer",
            "description": "Only material from the last N days. Omit for no "
                           "time limit (the window is measured against real time).",
        },
        "source": {
            "type": "string",
            "description": "Filter by mail source, e.g. outlook or gmail. "
                           "Omit for no filter.",
        },
        "tag": {
            "type": "string",
            "description": "Filter by label. Omit for no filter.",
        },
        "limit": {
            "type": "integer",
            "description": "Maximum number of results. Omit to let the "
                           "knowledge base decide.",
        },
    },
    ["query"],
)

GOOGLE_BRIDGE_SCHEMA = _schema(
    "google_bridge",
    "Call the external data bridge (the single entry point to calendars, "
    "mail and other outside systems)."
    " action says what to do (e.g. cal.list / cal.create / gmail.search / "
    "gmail.thread), params is that action's parameter object. Returns the "
    "backend's JSON as text."
    " When the backend is not configured it returns an explanatory string.",
    {
        "action": {
            "type": "string",
            "description": "Action name, e.g. cal.list, cal.create, "
                           "gmail.search, gmail.thread.",
        },
        "params": {
            "type": "object",
            "description": "Parameter object for the action. Pass an empty "
                           "object when it takes none.",
        },
    },
    ["action", "params"],
)

TG_CALL_SCHEMA = _schema(
    "tg_call",
    "Send a message or a file to a Telegram chat."
    " text is a plain text message; file_path is a local file path on the "
    "server (image / PDF / any file), sent as a document, optionally with "
    "a caption."
    " If both are given, the file goes first (with the caption), then the text."
    " Omit chat_id to send to the chat the current turn belongs to.",
    {
        "chat_id": {
            "type": "integer",
            "description": "Target Telegram chat id. Omit it to send to the "
                           "chat this turn belongs to.",
        },
        "text": {
            "type": "string",
            "description": "The plain text message to send.",
        },
        "file_path": {
            "type": "string",
            "description": "Absolute path of a local file to send.",
        },
        "caption": {
            "type": "string",
            "description": "Caption for the file.",
        },
    },
)

TOOL_SCHEMAS: List[Dict[str, Any]] = [
    KB_CALL_SCHEMA,
    GOOGLE_BRIDGE_SCHEMA,
    TG_CALL_SCHEMA,
]


def get_schemas() -> List[Dict[str, Any]]:
    """The tool schemas handed to the Messages API."""
    return [copy.deepcopy(schema) for schema in TOOL_SCHEMAS]


def get_schema(name: str) -> Optional[Dict[str, Any]]:
    """Look up a single schema by tool name."""
    for schema in TOOL_SCHEMAS:
        if schema["name"] == name:
            return copy.deepcopy(schema)
    return None


# ---------------------------------------------------------------- loading


def _load_module(tool_name: str) -> Any:
    """Import the module implementing ``tool_name``; ``None`` when unavailable."""
    if tool_name in _loaded_modules:
        return _loaded_modules[tool_name]
    if tool_name in _failed_modules:
        return None

    module_name = TOOL_MODULES.get(tool_name)
    if not module_name:
        _failed_modules[tool_name] = "unknown tool"
        return None

    module_path = os.path.join(TOOLS_DIR, module_name + ".py")
    if not os.path.exists(module_path):
        _failed_modules[tool_name] = "module %s.py not installed" % module_name
        return None

    try:
        # Loaded by path: the sibling modules are not a package and their
        # filenames are not importable as dotted names by accident.
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "aisc_tools_%s" % module_name, module_path
        )
        if spec is None or spec.loader is None:
            raise ImportError("no loader for %s" % module_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 -- a broken sibling must not kill us
        _failed_modules[tool_name] = "%s: %s" % (type(exc).__name__, exc)
        return None

    _loaded_modules[tool_name] = module
    return module


def _find_entry_point(module: Any, tool_name: str) -> Optional[Callable[..., Any]]:
    """Find the callable that implements the tool inside a loaded module."""
    # A function named exactly like the tool wins.
    candidate = getattr(module, tool_name, None)
    if callable(candidate):
        return candidate
    for name in _ENTRY_CANDIDATES:
        candidate = getattr(module, name, None)
        if callable(candidate):
            return candidate
    return None


def _filter_kwargs(func: Callable[..., Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Drop arguments the implementation does not accept, drop ``None`` values.

    Optional parameters are described as nullable in the contract, so a
    ``None`` means "not given" and must not be forwarded as a real value.
    """
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return dict(arguments)

    accepts_kwargs = any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        for param in signature.parameters.values()
    )
    if accepts_kwargs:
        return {key: value for key, value in arguments.items() if value is not None}

    allowed: Dict[str, Any] = {}
    for name, param in signature.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if name in arguments:
            value = arguments[name]
            if value is None and param.default is not inspect.Parameter.empty:
                continue
            allowed[name] = value
    return allowed


# ---------------------------------------------------------------- dispatch


def dispatch(name: str, arguments: Optional[Dict[str, Any]] = None) -> str:
    """Run a tool and return plain text for the model.

    Never raises: every failure becomes a short text the model can react to.
    """
    arguments = dict(arguments or {})

    if name not in TOOL_MODULES:
        return "Error: unknown tool %s. Available tools: kb_call, google_bridge, tg_call." % name

    module = _load_module(name)
    if module is None:
        reason = _failed_modules.get(name, "unknown error")
        return "Error: the tool %s is not installed or could not be loaded (%s). Answer with what you already know instead." % (name, reason)

    entry = _find_entry_point(module, name)
    if entry is None:
        return (
            "Error: the module for tool %s is loaded but has no callable entry point."
            "Answer with what you already know instead." % name
        )

    kwargs = _filter_kwargs(entry, arguments)
    try:
        result = entry(**kwargs)
    except Exception as exc:  # noqa: BLE001 -- report, never crash the round
        return "Error: the tool %s failed: %s: %s" % (name, type(exc).__name__, exc)

    if result is None:
        return "The tool %s ran but returned nothing." % name
    if isinstance(result, str):
        return result
    if isinstance(result, (dict, list)):
        import json

        try:
            return json.dumps(result, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            return str(result)
    return str(result)


def status() -> Dict[str, str]:
    """Which tools are currently loadable -- used by the self test."""
    result: Dict[str, str] = {}
    for tool_name in TOOL_MODULES:
        module = _load_module(tool_name)
        if module is None:
            result[tool_name] = "missing (%s)" % _failed_modules.get(tool_name, "")
        elif _find_entry_point(module, tool_name) is None:
            result[tool_name] = "no entry point"
        else:
            result[tool_name] = "ok"
    return result
