"""The runtime HTTP service.

Three endpoints (contract):

* ``POST /tg/webhook`` -- Telegram update.  Answers 200 immediately, the
  actual work happens on a background thread.
* ``POST /wake``       -- ``{"task": ..., "chat_id": ...}``.  Same deal.
* ``GET  /healthz``    -- ``{"ok": true}``.

``update_id`` de-duplication uses a local SQLite file, not an in-memory set:
Telegram retries a webhook, and an in-memory set would forget every id the
moment the process restarts.

The reply is pushed back to Telegram through the ``tg_call`` tool.
"""

import json
import os
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from runtime import config, registry  # noqa: E402
from runtime.loop import AgentLoop  # noqa: E402
from runtime.session import SessionStore  # noqa: E402

from runtime.state import ensure_state_dir as _ensure_state_dir
STATE_DIR = _ensure_state_dir()
DEDUPE_DB_PATH = os.path.join(STATE_DIR, "updates.sqlite3")

# Telegram retries a webhook for roughly a day; keep ids a bit longer than that.
DEDUPE_RETENTION_SECONDS = 48 * 3600

_LOG_LOCK = threading.Lock()
_LOG_FILE_HANDLE = None


# ------------------------------------------------------------------- logging


def _log(message: str) -> None:
    """Write a log line to stderr and, when configured, to a file.

    Secrets never reach here: callers pass already-safe strings.
    """
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = "[%s] %s" % (stamp, message)
    with _LOG_LOCK:
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except Exception:
            pass
        handle = _log_file_handle()
        if handle is not None:
            try:
                handle.write(line + "\n")
                handle.flush()
            except Exception:
                pass


def _log_file_handle():
    """Open the optional log file once and keep the handle."""
    global _LOG_FILE_HANDLE
    if _LOG_FILE_HANDLE is not None:
        return _LOG_FILE_HANDLE
    path = config.get("AISC_LOG_FILE")
    if not path:
        return None
    try:
        os.makedirs(os.path.dirname(os.path.abspath(str(path))), exist_ok=True)
        _LOG_FILE_HANDLE = open(str(path), "a", encoding="utf-8")
    except OSError:
        _LOG_FILE_HANDLE = None
    return _LOG_FILE_HANDLE


# ---------------------------------------------------------------- dedupe


class UpdateDedupe(object):
    """Remembers seen Telegram ``update_id`` values in a SQLite file.

    A file (not memory) because the process restarts and Telegram does not
    forget.  ``INSERT OR IGNORE`` on a unique key makes the check atomic
    across threads and processes.
    """

    def __init__(self, path: str = DEDUPE_DB_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._connection: Optional[sqlite3.Connection] = None
        self._init_db()

    def _init_db(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
        except OSError:
            pass
        # The file may have arrived read-only from the other machine (the
        # sync copies the permissions along). Make it writable, or sqlite
        # refuses to open it.
        if os.path.exists(self.path):
            try:
                if not os.access(self.path, os.W_OK):
                    os.chmod(self.path, 0o600)
            except OSError:
                pass
        try:
            self._connection = sqlite3.connect(self.path, check_same_thread=False)
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS seen_update ("
                "update_id INTEGER PRIMARY KEY,"
                "seen_at REAL NOT NULL)"
            )
            self._connection.commit()
        except sqlite3.Error as exc:
            _log("dedupe db unavailable (%s); updates will be processed again" % exc)
            self._connection = None

    def seen(self, update_id: Any) -> bool:
        """True when this update was already handled (and is now recorded)."""
        if update_id is None:
            return False
        try:
            numeric = int(update_id)
        except (TypeError, ValueError):
            return False

        with self._lock:
            if self._connection is None:
                return False
            try:
                cursor = self._connection.execute(
                    "INSERT OR IGNORE INTO seen_update (update_id, seen_at) VALUES (?, ?)",
                    (numeric, time.time()),
                )
                self._connection.commit()
                return cursor.rowcount == 0
            except sqlite3.Error as exc:
                _log("dedupe check failed: %s" % exc)
                return False

    def prune(self, retention_seconds: int = DEDUPE_RETENTION_SECONDS) -> int:
        """Drop ids older than the retention window; returns how many went."""
        with self._lock:
            if self._connection is None:
                return 0
            try:
                cutoff = time.time() - retention_seconds
                cursor = self._connection.execute(
                    "DELETE FROM seen_update WHERE seen_at < ?", (cutoff,)
                )
                self._connection.commit()
                return cursor.rowcount or 0
            except sqlite3.Error:
                return 0


# ------------------------------------------------------------- telegram glue


def _handle_access_gate(
    chat_id: Any, text: str
) -> Tuple[str, Optional[str], Optional[str]]:
    """The access-code gate. Returns ``(action, reply, model_text)``.

    ``action`` is one of:

      ``"reply"``  send ``reply`` to the user and stop -- the model is not
                   called at all. This is every step of the code exchange.
      ``"pass"``   let the message through to the model. ``model_text`` is
                   what the model should see: usually the user's message,
                   but right after the code was accepted it is the first
                   message that was held back while the code was asked
                   for. That way the model's history starts with what the
                   user actually said -- the code exchange never appears.

    A banned chat gets ``"reply"`` with the ban notice, forever.
    """
    from runtime import access

    gate = access.get_gate()

    if gate.is_banned(chat_id):
        return ("reply", access.BANNED, None)

    if gate.is_approved(chat_id):
        return ("pass", None, text)

    if not gate.is_asking(chat_id):
        # First contact: ask for the code. A real question is held back and
        # replayed once the code is accepted, so the model's history starts
        # with what the user actually said. Commands like /start are not
        # questions -- there is nothing to replay for those.
        gate.mark_asking(chat_id)
        if not is_bare_command(text):
            gate.set_pending(chat_id, text)
        _log("access gate: asking chat %s for the code" % chat_id)
        return ("reply", access.PROMPT_FOR_CODE, None)

    # We already asked; this message is the answer to that question.
    if access.check_code(text):
        gate.approve(chat_id)
        gate.clear_failures(chat_id)
        _log("access gate: chat %s approved" % chat_id)
        held_back = gate.take_pending(chat_id)
        if held_back is None:
            return ("reply", access.WELCOME, None)
        return ("pass", None, held_back)

    failures = gate.record_failure(chat_id)
    if failures >= access.MAX_FAILURES:
        gate.ban(chat_id)
        _log("access gate: chat %s banned after %d wrong codes"
             % (chat_id, failures))
        return ("reply", access.BANNED, None)

    _log("access gate: chat %s gave a wrong code (%d/%d)"
         % (chat_id, failures, access.MAX_FAILURES))
    return ("reply", access.WRONG_CODE, None)


# Commands that carry no question: they must not become the message the
# model replays after the code is accepted.
BARE_COMMANDS = ("/start", "/help")


def is_bare_command(text: str) -> bool:
    """True for a bare bot command like /start (possibly with a payload)."""
    first = str(text or "").strip().split()[0].lower() if str(text or "").strip() else ""
    return first in BARE_COMMANDS


PROACTIVE_COMMAND = "/proactive"


HELP_TEXT = (
    "I read your mail archive. Ask me things like:\n"
    "\u2022 what came in this week?\n"
    "\u2022 find that thread about the invoice\n"
    "\u2022 send me the attachment from that email\n\n"
    "/proactive \u2014 toggle a digest every 2 minutes"
)


def _handle_help_command(text: str) -> Optional[str]:
    """Answer /help with a fixed text; None when it is not that command."""
    first = str(text or "").strip().split()[0].lower() if str(text or "").strip() else ""
    if first not in ("/help", "/start"):
        return None
    return HELP_TEXT


def _handle_proactive_command(chat_id: Any, text: str) -> Optional[str]:
    """Handle the ``/proactive`` toggle command.

    Returns the reply to send, or None when the text is not this command
    (so the caller falls through to the agent).

    The command is intercepted here rather than left to the model: switching
    the reminder on must be deterministic and must not cost a model call.
    """
    stripped = str(text or "").strip()
    if stripped != PROACTIVE_COMMAND:
        return None

    from runtime.proactive import get_store

    now_on = get_store().toggle(chat_id)
    if now_on:
        reply = (
            "Proactive reminders are on.\n"
            "Every 2 minutes I will run on my own, with the task "
            "\"Summarize the emails from the past 1 day.\"\n"
            "Send /proactive again to switch it off."
        )
    else:
        reply = "Proactive reminders are off. Send /proactive to switch them on again."
    _log("proactive toggle for chat %s -> %s" % (chat_id, "on" if now_on else "off"))
    return reply


def _extract_chat_and_text(update: Dict[str, Any]) -> Tuple[Optional[Any], str]:
    """Pull ``(chat_id, text)`` out of a Telegram update.

    Handles plain messages, edited messages, channel posts and the
    ``text``/``caption`` split.
    """
    candidates = [
        update.get("message"),
        update.get("edited_message"),
        update.get("channel_post"),
        update.get("edited_channel_post"),
    ]
    for message in candidates:
        if not isinstance(message, dict):
            continue
        chat = message.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        text = message.get("text")
        if not text:
            text = message.get("caption")
        if chat_id is None:
            continue
        if not text:
            text = ""
        return chat_id, str(text)
    return None, ""


def _default_chat_id() -> Optional[Any]:
    """The configured default chat, used when /wake has no chat_id."""
    value = config.get("TELEGRAM_DEFAULT_CHAT_ID")
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def dispatch_tool(name: str, arguments: Optional[Dict[str, Any]] = None) -> str:
    """Run a tool through the registry.

    Kept as a module-level seam so the self test can replace it and stay
    completely offline.
    """
    return registry.dispatch(name, arguments)


def _send_to_telegram(chat_id: Any, text: str) -> None:
    """Push the agent's reply back to Telegram via the ``tg_call`` tool."""
    if not text:
        return
    result = dispatch_tool("tg_call", {"chat_id": chat_id, "text": text})
    _log("tg_call -> chat %s: %s" % (chat_id, str(result)[:200]))


# ------------------------------------------------------------------ handler


class AiscHandler(BaseHTTPRequestHandler):
    """HTTP handler for the three endpoints."""

    server_version = "aisc-runtime/1.0"

    # Set while answering a HEAD request: headers and Content-Length are
    # sent exactly as for GET, but the body is suppressed.  BaseHTTPRequest-
    # Handler has no default do_HEAD, so without this every HEAD (uptime
    # checks, reviewers' curl -I) got 501.
    _head_only = False

    # The agent needs these; they are attached to the server object.
    agent: Optional[AgentLoop] = None
    dedupe: Optional[UpdateDedupe] = None

    # Keep the console quiet -- the runtime has its own logging.
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        _log("%s %s" % (self.address_string(), format % args))

    def _respond(self, status: int, payload: Any = None) -> None:
        if payload is None:
            body = b""
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and not self._head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _respond_raw(self, status: int, body: str,
                     headers: Optional[Dict[str, str]] = None) -> None:
        """Send a body that is not json.

        Used by the web channel, which serves one HTML page, a text export
        and json depending on the path.
        """
        payload = (body or "").encode("utf-8")
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload and not self._head_only:
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _respond_html(self, status: int, html: str) -> None:
        """Send an HTML page."""
        self._respond_raw(status, html, {"Content-Type": "text/html; charset=utf-8"})

    def _respond_text(self, status: int, text: str,
                      headers: Optional[Dict[str, str]] = None) -> None:
        """Send plain text (the transcript export, for instance)."""
        head = {"Content-Type": "text/plain; charset=utf-8"}
        if headers:
            head.update(headers)
        self._respond_raw(status, text, head)

    def _query_params(self) -> Dict[str, List[str]]:
        """The query string of the current request."""
        if "?" not in self.path:
            return {}
        try:
            from urllib.parse import parse_qs

            return parse_qs(self.path.split("?", 1)[1])
        except Exception:  # noqa: BLE001 -- a broken query string is not fatal
            return {}

    def _read_json(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    # ------------------------------------------------------------- methods

    def do_HEAD(self) -> None:
        """HEAD is GET without the response body.

        Health checkers and reviewers use ``curl -I``; BaseHTTPRequestHandler
        answers 501 to HEAD unless this method exists.
        """
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/healthz":
            self._respond(200, {"ok": True})
            return
        # Web channel (Task3).  Imported lazily so a broken web layer can
        # never take the Telegram endpoints down with it.
        if path == "/" or path.startswith("/web"):
            try:
                from runtime import web_api

                answer = web_api.handle_get(path, self._query_params())
            except Exception as exc:  # noqa: BLE001 -- the page must still answer
                _log("web GET %s failed: %s: %s" % (path, type(exc).__name__, exc))
                answer = None
            if answer is not None:
                status, body, headers = answer
                self._respond_raw(status, body, headers)
                return
        self._respond(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"

        if path == "/tg/webhook":
            self._handle_webhook()
            return
        if path == "/wake":
            self._handle_wake()
            return
        # Web channel (Task3): a session and a question.
        if path.startswith("/web"):
            payload = self._read_json()
            try:
                from runtime import web_api

                answer = web_api.handle_post(path, payload)
            except Exception as exc:  # noqa: BLE001 -- the page must still answer
                _log("web POST %s failed: %s: %s" % (path, type(exc).__name__, exc))
                answer = None
            if answer is not None:
                status, body, headers = answer
                self._respond_raw(status, body, headers)
                return
        self._respond(404, {"ok": False, "error": "not found"})

    # ------------------------------------------------------------ handlers

    def _handle_webhook(self) -> None:
        payload = self._read_json()
        # Answer first -- Telegram times out on slow webhooks.
        self._respond(200, {"ok": True})

        update_id = payload.get("update_id")
        dedupe = self.dedupe
        if dedupe is not None and dedupe.seen(update_id):
            _log("webhook update %s already handled, skipping" % update_id)
            return

        thread = threading.Thread(
            target=self._process_webhook,
            args=(payload,),
            name="aisc-webhook-%s" % update_id,
            daemon=True,
        )
        thread.start()

    def _process_webhook(self, payload: Dict[str, Any]) -> None:
        try:
            chat_id, text = _extract_chat_and_text(payload)
            if chat_id is None:
                _log("webhook without a chat id, nothing to do")
                return
            if not text.strip():
                _log("webhook without text (chat %s), nothing to do" % chat_id)
                return

            # The access gate runs before anything else reaches the model.
            # Nothing of the code exchange ever becomes model context.
            gate_action, gate_reply, gate_model_text = _handle_access_gate(chat_id, text)
            if gate_action == "reply":
                _send_to_telegram(chat_id, gate_reply)
                return

            # Fixed-answer commands are handled here, never by the model.
            help_reply = _handle_help_command(text)
            if help_reply is not None:
                _send_to_telegram(chat_id, help_reply)
                return

            # The /proactive toggle is handled here, never by the model.
            command_reply = _handle_proactive_command(chat_id, text)
            if command_reply is not None:
                _send_to_telegram(chat_id, command_reply)
                return

            agent = self.agent
            if agent is None:
                _log("no agent configured, dropping message")
                return

            reply = agent.run_turn(chat_id, gate_model_text or text)
            # The model often sends its own reply with tg_call. Sending
            # the text again here would give the user two copies.
            if _model_replied.pop(chat_id, False):
                _log("the model sent its own reply to chat %s, not sending another"
                     % chat_id)
            else:
                _send_to_telegram(chat_id, reply)
        except Exception as exc:  # noqa: BLE001 -- background thread must not die
            _log("webhook processing failed: %s: %s" % (type(exc).__name__, exc))

    def _handle_wake(self) -> None:
        payload = self._read_json()
        self._respond(200, {"ok": True})

        thread = threading.Thread(
            target=self._process_wake,
            args=(payload,),
            name="aisc-wake",
            daemon=True,
        )
        thread.start()

    def _process_wake(self, payload: Dict[str, Any]) -> None:
        try:
            task = str(payload.get("task") or "").strip()
            if not task:
                _log("wake without a task, nothing to do")
                return

            chat_id = payload.get("chat_id")
            if chat_id is None or chat_id == "":
                chat_id = _default_chat_id()
            if chat_id is None:
                _log("wake without chat_id and no default configured, dropping task")
                return

            agent = self.agent
            if agent is None:
                _log("no agent configured, dropping task")
                return

            # A chat that has not passed the access gate must not have
            # model turns spent on it.
            try:
                from runtime import access

                gate = access.get_gate()
                if gate.is_banned(chat_id) or not gate.is_approved(chat_id):
                    _log("wake: chat %s has not passed the access gate, skipping"
                         % chat_id)
                    return
            except Exception as exc:  # noqa: BLE001 -- never skip silently on an error
                _log("wake: access gate check failed: %s: %s"
                     % (type(exc).__name__, exc))
                return

            reply = agent.run_turn(chat_id, task)
            if _model_replied.pop(chat_id, False):
                _log("the model sent its own reply to chat %s, not sending another"
                     % chat_id)
            else:
                _send_to_telegram(chat_id, reply)
        except Exception as exc:  # noqa: BLE001
            _log("wake processing failed: %s: %s" % (type(exc).__name__, exc))


# ------------------------------------------------------------------ server


SEARCHING_NOTICE = "Searching Your Inbox..."

# Only these tools put the "searching..." notice up. A tool that does not
# look anything up (sending a message, for one) must not make the user
# think the assistant is busy searching.
SEARCHING_TOOLS = ("kb_call",)

# The notices that are currently up, per chat: chat_id -> [message_id, ...].
# A turn can run several lookups, each with its own notice.
_searching_notices: Dict[Any, List[int]] = {}

# Chats where the model already sent its own reply during this turn.
# The server must not send a second copy on top of it.
_model_replied: Dict[Any, bool] = {}


def _send_searching_notice(chat_id: Any, tool_name: str) -> bool:
    """Put up the short "Searching Your Inbox..." notice while a lookup runs.

    Only for the tools that actually search. Returns True when a notice
    is now up, so the agent loop knows to take it down at the end of the
    turn -- the user is then left with just the answer.
    """
    if tool_name not in SEARCHING_TOOLS:
        return False
    if chat_id in _searching_notices:
        # A notice is already up for this chat; one is enough.
        return True
    try:
        from tools.tg_call import send_notice

        message_id = send_notice(chat_id=chat_id, text=SEARCHING_NOTICE)
        if message_id is not None:
            _searching_notices.setdefault(chat_id, []).append(message_id)
            return True
    except Exception as exc:  # noqa: BLE001 -- a notice is best-effort
        _log("could not send the searching notice: %s: %s"
             % (type(exc).__name__, exc))
    return False


def _clear_searching_notice(chat_id: Any, tool_name: str) -> None:
    """Take one "Searching Your Inbox..." notice down again.

    The most recent one is removed: lookups finish in the order they
    started, so the newest notice is the one that just finished.
    """
    if tool_name not in SEARCHING_TOOLS:
        return
    pending = _searching_notices.get(chat_id)
    if not pending:
        return
    message_id = pending.pop()
    if not pending:
        _searching_notices.pop(chat_id, None)
    try:
        from tools.tg_call import delete_notice

        delete_notice(chat_id=chat_id, message_id=message_id)
    except Exception as exc:  # noqa: BLE001 -- best-effort
        _log("could not delete the searching notice: %s: %s"
             % (type(exc).__name__, exc))


def _note_tool_end(chat_id: Any, tool_name: str) -> None:
    """Called after every single tool.

    The only thing that matters here: if the model sent its own reply via
    ``tg_call``, remember it -- the server then does not send a second
    copy of the same text on top of it.

    The "Searching Your Inbox..." notice is NOT taken down here: it stays
    up for the whole turn and is removed by :func:`_end_turn`.
    """
    if tool_name == "tg_call":
        _model_replied[chat_id] = True


def _end_turn(chat_id: Any) -> None:
    """The turn is over -- take the searching notice down."""
    _clear_searching_notice(chat_id, "kb_call")


def build_server(
    host: Optional[str] = None,
    port: Optional[int] = None,
    agent: Optional[AgentLoop] = None,
    dedupe: Optional[UpdateDedupe] = None,
) -> ThreadingHTTPServer:
    """Create (but do not start) the HTTP server."""
    host = host or str(config.get("AISC_HOST", "0.0.0.0"))
    port = port if port is not None else config.get_int("AISC_PORT", 8788)

    if agent is None:
        agent = AgentLoop(
            on_tool_start=_send_searching_notice,
            on_tool_end=_note_tool_end,
            on_turn_end=_end_turn,
        )

    handler = type(
        "BoundAiscHandler",
        (AiscHandler,),
        {"agent": agent, "dedupe": dedupe or UpdateDedupe()},
    )
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def serve_forever(
    host: Optional[str] = None,
    port: Optional[int] = None,
    agent: Optional[AgentLoop] = None,
    dedupe: Optional[UpdateDedupe] = None,
    start_reminders: bool = True,
) -> None:
    """Run the service until interrupted."""
    # Restarting the service is a factory reset: the conversation history
    # and the proactive switches from the previous run are thrown away.
    # It happens before the server is built so the dedupe table is wiped
    # before anything opens it.
    try:
        from runtime import reset

        report = reset.factory_reset()
        _log("factory reset: removed %d item(s) from %s"
             % (len(report["removed"]), report["state_dir"]))
    except Exception as exc:  # noqa: BLE001 -- a failed reset must not stop the service
        _log("factory reset failed: %s: %s" % (type(exc).__name__, exc))

    server = build_server(host=host, port=port, agent=agent, dedupe=dedupe)
    actual_host, actual_port = server.server_address[0], server.server_address[1]
    _log("aisc runtime listening on %s:%s" % (actual_host, actual_port))
    _log("tools: %s" % ", ".join("%s=%s" % kv for kv in registry.tool_status().items()))

    if start_reminders and config.get_bool("AISC_PROACTIVE_ENABLED", True):
        # The reminder thread lives inside this process. The service is
        # started by hand and stays up until the machine reboots, so the
        # reminders keep coming for as long as it is alive.
        try:
            from runtime.proactive import ReminderThread, DEFAULT_INTERVAL_SECONDS

            interval = config.get_int("AISC_PROACTIVE_INTERVAL", DEFAULT_INTERVAL_SECONDS)
            ReminderThread(agent=server.RequestHandlerClass.agent, interval=interval).start()
        except Exception as exc:  # noqa: BLE001 -- a broken reminder must not stop the service
            _log("could not start the proactive reminder thread: %s: %s"
                 % (type(exc).__name__, exc))

    # The new event-driven scheduler is off by default.  A deployment that
    # switches it on must also set AISC_PROACTIVE_ENABLED=0: two push
    # mechanisms running together would double-notify.
    if start_reminders and config.get_bool("AISC_PUSH_ENABLED", False):
        try:
            from runtime.push_scheduler import start_push_service

            service = start_push_service()
            _log("push scheduler started: poll=%ss"
                 % config.get_int("AISC_PUSH_POLL_SECONDS", 30))
            if service is not None:
                server.push_service = service
        except Exception as exc:  # noqa: BLE001 -- a broken scheduler must not stop the service
            _log("could not start the push scheduler: %s: %s"
                 % (type(exc).__name__, exc))

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log("shutting down")
    finally:
        server.server_close()


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        from runtime import selftest

        return selftest.main()
    serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
