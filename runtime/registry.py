"""Runtime-side view of the tool registry.

The registry itself lives in ``tools/registry.py`` (it belongs to the tool
side); this module is the thin facade the agent loop uses, so the runtime
never has to know where the schemas come from.

Import of the sibling modules is lazy and failure tolerant: a missing tool
implementation degrades to a short "not installed" text instead of taking the
service down.
"""

import os
import sys
from typing import Any, Dict, List, Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    from tools import registry as _registry
except Exception:  # noqa: BLE001 -- fall back to a path-based import
    import importlib.util

    _spec = importlib.util.spec_from_file_location(
        "aisc_tools_registry", os.path.join(PROJECT_ROOT, "tools", "registry.py")
    )
    if _spec is None or _spec.loader is None:
        raise
    _registry = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = _registry
    _spec.loader.exec_module(_registry)


def get_tool_schemas() -> List[Dict[str, Any]]:
    """Anthropic tool schemas for the three runtime tools."""
    return _registry.get_schemas()


def get_tool_schema(name: str) -> Optional[Dict[str, Any]]:
    """A single tool schema by name."""
    return _registry.get_schema(name)


# Short aliases, so callers can use the same names either way.
get_schemas = get_tool_schemas
get_schema = get_tool_schema


def dispatch(name: str, arguments: Optional[Dict[str, Any]] = None) -> str:
    """Execute a tool by name and return plain text for the model."""
    return _registry.dispatch(name, arguments)


def tool_status() -> Dict[str, str]:
    """Availability of each tool (used by the self test and /healthz)."""
    return _registry.status()
