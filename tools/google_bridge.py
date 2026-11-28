#!/usr/bin/env python3
"""google_bridge — configuration-driven bridge to an external Google backend.

Contract signature:
    google_bridge(action: str, params: object) -> str

The endpoint and secret come from ~/.aisc/config.json (keys
AISC_GOOGLE_ENDPOINT / AISC_GOOGLE_SECRET), optionally overridden by the
environment. If nothing is configured, the function returns an explanatory
string — it never raises.

This module implements the protocol itself. It does NOT import or invoke
~/innovative/google-bridge; that project stays untouched.

Usage:
    python3 tools/google_bridge.py cal.list '{"maxResults": 5}'
    python3 tools/google_bridge.py --selftest
"""

import argparse
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

TIMEOUT_SECONDS = 30
CONFIG_DIR_NAME = ".aisc"
CONFIG_FILE_NAME = "config.json"

# Action names follow the existing google-bridge semantics. The bridge itself
# only relays; the action names exist so a bad action can be reported with a
# useful list instead of a generic failure.
KNOWN_ACTIONS = [
    "cal.list",
    "cal.get",
    "cal.create",
    "cal.update",
    "cal.delete",
    "cal.freebusy",
    "cal.quickAdd",
    "gmail.search",
    "gmail.thread",
    "gmail.labels",
]


def config_path() -> str:
    """Where the config file is expected. Derived from $HOME, never hardcoded."""
    home = os.path.expanduser("~")
    return os.path.join(home, CONFIG_DIR_NAME, CONFIG_FILE_NAME)


def load_config() -> Dict[str, Any]:
    """Read ~/.aisc/config.json. Returns {} when missing or broken."""
    path = config_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (IOError, OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _setting(key: str, config: Dict[str, Any]) -> str:
    """Environment wins over the config file (same precedence as the runtime)."""
    env = os.environ.get(key)
    if env:
        return env.strip()
    value = config.get(key)
    if isinstance(value, str):
        return value.strip()
    return ""


def endpoint_and_secret() -> tuple:
    """Return (endpoint, secret, config) — endpoint may be empty."""
    config = load_config()
    endpoint = _setting("AISC_GOOGLE_ENDPOINT", config)
    secret = _setting("AISC_GOOGLE_SECRET", config)
    return endpoint, secret, config


def google_bridge(action: str, params: object = None) -> str:
    """Relay one action to the configured backend. Returns plain text.

    Never raises: every failure mode becomes an explanatory string.
    """
    try:
        action_name = (action or "").strip()
        if not action_name:
            return ("google-bridge call failed: the action must not be empty. Available actions: %s"
                    % "、".join(KNOWN_ACTIONS))

        if action_name not in KNOWN_ACTIONS:
            # an unknown action is always a caller mistake, so report it first
            # — including the list of actions that do work
            return ("google-bridge does not know the action \u201c%s\u201d.\n"
                    "Available actions: %s"
                    % (action_name, ", ".join(KNOWN_ACTIONS)))

        endpoint, secret, config = endpoint_and_secret()
        if not endpoint:
            return ("google-bridge is not configured: AISC_GOOGLE_ENDPOINT is not set.\n"
                    "Add \"AISC_GOOGLE_ENDPOINT\": \"https://.../endpoint\" to %s "
                    "(optionally \"AISC_GOOGLE_SECRET\": \"...\"), or set the "
                    "environment variable of the same name, and try again.\n"
                    "Available actions: %s"
                    % (config_path(), ", ".join(KNOWN_ACTIONS)))

        payload = {
            "action": action_name,
            "params": params if params is not None else {},
            "secret": secret,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:500]
            except Exception:
                detail = ""
            return ("google-bridge request failed: HTTP %s %s. %s"
                    % (exc.code, exc.reason, detail))
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, socket.timeout):
                return ("google-bridge request failed: timed out (over %d seconds)."
                        % TIMEOUT_SECONDS)
            return ("google-bridge request failed: cannot reach the backend (%s)." % reason)
        except socket.timeout:
            return ("google-bridge request failed: timed out (over %d seconds)."
                    % TIMEOUT_SECONDS)

        text = raw.decode("utf-8", "replace")
        try:
            parsed = json.loads(text)
        except ValueError:
            # backend answered with plain text; hand it back as-is
            return text
        return json.dumps(parsed, ensure_ascii=False, indent=2, sort_keys=True)
    except Exception as exc:  # the tool must never take the agent down
        return ("google-bridge call failed: %s: %s" % (type(exc).__name__, exc))


def _selftest() -> int:
    """Offline self test. Never touches the network."""
    import shutil
    import tempfile

    failures = []

    def check(name, condition, detail=""):
        if condition:
            print("  PASS  %s" % name)
        else:
            print("  FAIL  %s %s" % (name, detail))
            failures.append(name)

    tmp_root = tempfile.mkdtemp(prefix="aisc_gb_selftest_", dir=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tmp"))
    old_home = os.environ.get("HOME")
    old_endpoint = os.environ.get("AISC_GOOGLE_ENDPOINT")
    old_secret = os.environ.get("AISC_GOOGLE_SECRET")
    try:
        os.environ["HOME"] = tmp_root
        os.environ.pop("AISC_GOOGLE_ENDPOINT", None)
        os.environ.pop("AISC_GOOGLE_SECRET", None)

        # 1. unconfigured
        out = google_bridge("cal.list", {})
        check("unconfigured returns text", isinstance(out, str))
        check("unconfigured says not configured", "not configured" in out, out[:80])
        check("unconfigured does not raise", True)

        # 2. unknown action
        out = google_bridge("bogus.action", {})
        check("unknown action lists actions", "cal.list" in out and "gmail.search" in out,
              out[:120])

        # 3. empty action
        out = google_bridge("", {})
        check("empty action handled", isinstance(out, str) and len(out) > 0)

        # 4. config file present but endpoint empty
        cfg_dir = os.path.join(tmp_root, ".aisc")
        os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as handle:
            json.dump({"AISC_GOOGLE_SECRET": "s3cret"}, handle)
        out = google_bridge("gmail.search", {"q": "x"})
        check("config without endpoint -> not configured", "not configured" in out, out[:80])

        # 5. endpoint pointing at a dead port -> error text, no exception
        with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as handle:
            json.dump({"AISC_GOOGLE_ENDPOINT": "http://127.0.0.1:9/none",
                       "AISC_GOOGLE_SECRET": "s3cret"}, handle)
        out = google_bridge("gmail.search", {"q": "x"})
        check("dead endpoint returns error text",
              isinstance(out, str) and "failed" in out, out[:120])

        # 6. a local HTTP stub to check the request shape (still offline)
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        captured = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                captured["body"] = self.rfile.read(length).decode("utf-8")
                captured["path"] = self.path
                reply = json.dumps({"ok": True, "items": [1, 2]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        try:
            with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as handle:
                json.dump({"AISC_GOOGLE_ENDPOINT": "http://127.0.0.1:%d/hook" % port,
                           "AISC_GOOGLE_SECRET": "s3cret"}, handle)
            out = google_bridge("cal.list", {"maxResults": 2})
            check("configured call returns JSON text", "\"ok\"" in out, out[:120])
            body = json.loads(captured.get("body", "{}"))
            check("request carries action", body.get("action") == "cal.list")
            check("request carries params", body.get("params") == {"maxResults": 2})
            check("request carries secret", body.get("secret") == "s3cret")
        finally:
            server.shutdown()
            server.server_close()
    finally:
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        for key, value in (("AISC_GOOGLE_ENDPOINT", old_endpoint),
                           ("AISC_GOOGLE_SECRET", old_secret)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(tmp_root, ignore_errors=True)

    print("")
    if failures:
        print("SELFTEST FAILED: %d checks failed" % len(failures))
        return 1
    print("SELFTEST OK")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="google_bridge — external data bridge")
    parser.add_argument("action", nargs="?", help="action name, e.g. cal.list")
    parser.add_argument("params", nargs="?", default="{}", help="JSON params")
    parser.add_argument("--selftest", action="store_true", help="run the offline self test")
    parser.add_argument("--list-actions", action="store_true", help="print known actions")
    args = parser.parse_args(argv)

    if args.selftest:
        return _selftest()
    if args.list_actions:
        print("\n".join(KNOWN_ACTIONS))
        return 0
    if not args.action:
        parser.print_help()
        return 2

    try:
        params = json.loads(args.params) if args.params else {}
    except ValueError:
        print("params 不是合法 JSON")
        return 2
    print(google_bridge(args.action, params))
    return 0


if __name__ == "__main__":
    sys.exit(main())
