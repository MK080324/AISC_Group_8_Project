"""The web channel's endpoints.

The shape of a request is deliberately the same as the Telegram channel:
**answer first, work afterwards**.  ``POST /web/chat`` returns 202 with a
turn id before the model has said anything, so the page can show "working
on it" on the first byte instead of spinning.

The endpoints:

===========================  ============================================
``GET  /``                   the conversation page
``GET  /web/calendar``       the approval page
``GET  /web/ledger``         the ledger page
``POST /web/session``        issue a random session id
``POST /web/chat``           ask a question -> 202 + turn id
``GET  /web/turn``           the state of one turn
``GET  /web/transcript``     the rounds of one session as JSON
``GET  /web/transcript.txt`` the same as readable plain text
``GET  /web/health``         window, limits and capabilities
===========================  ============================================

The functions here do the work and return plain tuples, so they can be
tested without a socket.  ``runtime/server.py`` only routes.
"""

import json
import os
import secrets
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from runtime import config, errors, web_agent, web_guard, web_transcript  # noqa: E402

# The header a client may use instead of putting the session in the body.
SESSION_HEADER = "X-AISC-Session"

# A question longer than this is cut down.  The runtime has a hard turn
# limit anyway; cutting here keeps one paste from becoming a denial of
# service for everybody else.
MAX_QUESTION_CHARS = 10000

# How many turns are kept in memory.  The transcript on disk is the real
# record; this is only the live view.
MAX_LIVE_TURNS = 500

JsonBody = Dict[str, Any]
Response = Tuple[int, str, Dict[str, str]]


class TurnRegistry(object):
    """The turns that are running or have just finished."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turns: Dict[str, web_agent.Turn] = {}
        self._order: List[str] = []

    def add(self, turn: web_agent.Turn) -> None:
        with self._lock:
            self._turns[turn.turn_id] = turn
            self._order.append(turn.turn_id)
            while len(self._order) > MAX_LIVE_TURNS:
                old = self._order.pop(0)
                self._turns.pop(old, None)

    def get(self, turn_id: str) -> Optional[web_agent.Turn]:
        with self._lock:
            return self._turns.get(turn_id)

    def count(self) -> int:
        with self._lock:
            return len(self._turns)


_REGISTRY = TurnRegistry()

# The seams the self test uses to replace the model and the tools.  They
# exist so the whole web chain can be exercised offline.
_model_call_override: Optional[Any] = None
_tool_dispatch_override: Optional[Any] = None


def set_model_call(func: Optional[Any]) -> None:
    """Replace the model call (self test only)."""
    global _model_call_override
    _model_call_override = func


def set_tool_dispatch(func: Optional[Any]) -> None:
    """Replace the tool dispatch (self test only)."""
    global _tool_dispatch_override
    _tool_dispatch_override = func


def registry() -> TurnRegistry:
    """The process-wide turn registry."""
    return _REGISTRY


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _json_response(status: int, payload: Any,
                   headers: Optional[Dict[str, str]] = None) -> Response:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    head = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        head.update(headers)
    return (status, body.decode("utf-8"), head)


def _text_response(status: int, text: str,
                   content_type: str = "text/plain; charset=utf-8",
                   headers: Optional[Dict[str, str]] = None) -> Response:
    head = {"Content-Type": content_type}
    if headers:
        head.update(headers)
    return (status, text, head)


def _query_value(query: Optional[Dict[str, Any]], key: str) -> str:
    if not query:
        return ""
    value = query.get(key)
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "").strip()


def web_enabled() -> bool:
    """The web channel can be switched off without touching the code."""
    return config.get_bool("AISC_WEB_ENABLED", True)


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------


def handle_session(payload: Optional[JsonBody] = None) -> JsonBody:
    """Issue a fresh random session id.

    A new id every time is the point: two visits must not be able to see
    each other's history (FR-15).
    """
    session_id = web_guard.new_session()
    return {
        "ok": True,
        "session_id": session_id,
        "window": {
            "open": web_guard.in_window(),
            "remaining": web_guard.window_remaining(),
        },
    }


def handle_chat(payload: Optional[JsonBody] = None) -> Tuple[int, JsonBody]:
    """Ask a question.  Returns ``(202, {"turn_id": ...})`` immediately.

    A session id is accepted only when this process issued it.  A missing
    or unknown id is not an error the page can trigger (the page always
    calls ``/web/session`` first), but it must not mint a fresh session:
    otherwise a client could rotate ids to escape the per-session limit.
    Such requests share one anonymous bucket and get the stricter of the
    two limits.
    """
    body = payload or {}
    requested_session = str(body.get("session_id") or "").strip()
    text = str(body.get("text") or "").strip()
    expectation = str(body.get("expectation") or "").strip()

    identified = bool(requested_session) and web_guard.session_known(
        requested_session)
    session_id = requested_session if identified else web_guard.ANONYMOUS_SESSION

    if not text:
        return (400, {
            "ok": False,
            "error_kind": "bad_request",
            "message": "The question cannot be empty. Please write a sentence and send it again.",
        })

    if len(text) > MAX_QUESTION_CHARS:
        text = text[:MAX_QUESTION_CHARS]

    if not web_guard.in_window():
        return (403, {
            "ok": False,
            "error_kind": "window_closed",
            "message": errors.render(errors.KIND_WINDOW_CLOSED),
        })

    allowed, message = web_guard.check_rate(session_id)
    if not allowed:
        return (429, {
            "ok": False,
            "error_kind": "rate_limited",
            "message": message,
        })

    turn_id = "t-" + secrets.token_urlsafe(8)
    turn = web_agent.Turn(turn_id, session_id, text, expectation)
    _REGISTRY.add(turn)

    thread = threading.Thread(
        target=_run_turn,
        args=(turn,),
        name="aisc-web-turn-%s" % turn_id,
        daemon=True,
    )
    thread.start()

    return (202, {
        "ok": True,
        "turn_id": turn_id,
        # Never hand a fresh id to a caller that did not present a valid
        # one; the page already holds the id it got from /web/session.
        "session_id": requested_session if identified else "",
        "session_kind": "issued" if identified else "anonymous",
    })


def _run_turn(turn: web_agent.Turn) -> None:
    """Run one turn in the background and record what happened."""
    try:
        chat_id = web_transcript.chat_id_for(turn.session_id)
        web_agent.run_web_turn(
            chat_id,
            turn.question,
            turn=turn,
            model_call=_model_call_override,
            tool_dispatch=_tool_dispatch_override,
            store=web_transcript.session_store(),
        )
    except Exception as exc:  # noqa: BLE001 -- a turn must never kill the thread
        turn.status = "error"
        turn.error_kind = errors.KIND_TOOL_FAILED
        turn.reply = errors.render(errors.KIND_TOOL_FAILED)
        try:
            sys.stderr.write("[aisc] web turn failed: %s\n" % type(exc).__name__)
        except Exception:  # noqa: BLE001
            pass
    finally:
        turn.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        if turn.expectation:
            web_transcript.write_expectations(
                turn.session_id, {"1": turn.expectation}
            )


def handle_turn(query: Optional[Dict[str, Any]] = None) -> Tuple[int, JsonBody]:
    """The state of one turn."""
    turn_id = _query_value(query, "turn_id")
    session_id = _query_value(query, "session_id")
    turn = _REGISTRY.get(turn_id)
    if turn is None:
        return (404, {
            "ok": False,
            "error": "not found",
            "message": "That turn is no longer available. Please ask again.",
        })
    if not session_id or turn.session_id != session_id:
        return (404, {
            "ok": False,
            "error": "not found",
            "message": "That turn is no longer available. Please ask again.",
        })
    payload = turn.to_dict()
    payload["ok"] = True
    return (200, payload)


def handle_transcript(query: Optional[Dict[str, Any]] = None) -> Tuple[int, JsonBody]:
    """The rounds of one session, as JSON."""
    session_id = _query_value(query, "session_id")
    if not session_id:
        return (400, {
            "ok": False,
            "error_kind": "bad_request",
            "message": "The session id is missing.",
        })
    records = web_transcript.session_store().read_messages(
        web_transcript.chat_id_for(session_id)
    )
    rounds = web_transcript.turn_view(records)
    return (200, {
        "ok": True,
        "session_id": session_id,
        "turns": rounds,
    })


def handle_transcript_text(query: Optional[Dict[str, Any]] = None) -> Tuple[int, str]:
    """The rounds of one session, as readable plain text."""
    session_id = _query_value(query, "session_id")
    if not session_id:
        return (400, errors.render(errors.KIND_NO_RESULT))
    text = web_transcript.export_text(session_id)
    return (200, text)


def handle_health() -> Tuple[int, JsonBody]:
    """Window, limits and what the page can do.

    The capability list names what the assistant can do, never the name of
    an internal tool (FR-11).
    """
    counters = web_guard.get_guard().counters()
    return (200, {
        "ok": True,
        "window": {
            "open": web_guard.in_window(),
            "remaining": web_guard.window_remaining(),
        },
        "limits": {
            "per_session_per_min": web_guard.get_guard().per_session_limit(),
            "global_per_min": web_guard.get_guard().global_limit(),
        },
        "live_turns": _REGISTRY.count(),
        "counters": counters,
        "capabilities": [
            "search the mail archive",
            "filter by time, source and tag",
            "show the source id of every mail a reply is based on",
            "export the transcript as plain text",
        ],
        "product": web_agent.PRODUCT_NAME if hasattr(web_agent, "PRODUCT_NAME") else "AISC-Email-Helper",
    })


# ---------------------------------------------------------------------------
# calendar approval (page B)
# ---------------------------------------------------------------------------

_PROPOSAL_ORDER = {
    "proposed": 0,
    "questioned": 1,
    "approved": 2,
    "write_failed": 3,
    "written": 4,
    "rejected": 5,
}


def calendar_service() -> Any:
    """A fresh store+machine for one request (files are the source of truth)."""
    from runtime import calendar_approval, calendar_store

    return calendar_approval.ApprovalMachine(calendar_store.CalendarStore())


def _proposal_summary(proposal: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": proposal.get("id"),
        "title": proposal.get("title"),
        "when": proposal.get("when"),
        "deadline": proposal.get("deadline"),
        "certainty": proposal.get("certainty"),
        "status": proposal.get("status"),
        "source_email_id": proposal.get("source_email_id"),
        "source_subject": proposal.get("source_subject"),
        "source_from": proposal.get("source_from"),
        "source_date": proposal.get("source_date"),
        "created_at": proposal.get("created_at"),
        "event_id": proposal.get("event_id"),
        "status_note": proposal.get("status_note"),
        "history": proposal.get("history", []),
    }


def _sorted_proposals(proposals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    newest_first = sorted(
        proposals,
        key=lambda item: (str(item.get("created_at", "")), str(item.get("id", ""))),
        reverse=True,
    )
    return sorted(
        newest_first,
        key=lambda item: _PROPOSAL_ORDER.get(str(item.get("status", "")), 9),
    )


def handle_calendar_state() -> Tuple[int, JsonBody]:
    """Everything page B needs: proposals, events, audit, backend wording."""
    try:
        machine = calendar_service()
        proposals = [_proposal_summary(item) for item in _sorted_proposals(machine.list())]
        audit = machine.audit()
        return (200, {
            "ok": True,
            "proposals": proposals,
            "events": machine.store.list_events(),
            "audit": audit,
            "backend_note": calendar_store_note(),
        })
    except Exception as exc:  # noqa: BLE001 -- the page must still answer
        return (503, {
            "ok": False,
            "error_kind": errors.KIND_CALENDAR_UNAVAILABLE,
            "message": errors.render(errors.KIND_CALENDAR_UNAVAILABLE),
            "detail": type(exc).__name__,
        })


def calendar_store_note() -> str:
    from runtime import calendar_store

    return calendar_store.BACKEND_NOTE


def handle_calendar_detail(query: Optional[Dict[str, Any]] = None) -> Tuple[int, JsonBody]:
    proposal_id = _query_value(query, "id")
    if not proposal_id:
        return (400, {"ok": False, "error_kind": "bad_request",
                      "message": "The proposal id is missing."})
    try:
        machine = calendar_service()
        proposal = machine.get(proposal_id)
    except Exception:  # noqa: BLE001
        return (503, {"ok": False,
                      "error_kind": errors.KIND_CALENDAR_UNAVAILABLE,
                      "message": errors.render(errors.KIND_CALENDAR_UNAVAILABLE)})
    if proposal is None:
        return (404, {"ok": False, "error_kind": "not_found",
                      "message": "This proposal was not found."})
    return (200, {
        "ok": True,
        "proposal": proposal,
        "events": [event for event in machine.store.list_events()
                   if str(event.get("approved_ref")) == str(proposal_id)],
        "backend_note": calendar_store_note(),
    })


def handle_calendar_propose(payload: Optional[JsonBody] = None) -> Tuple[int, JsonBody]:
    """Extract candidates from real archive mail and propose (never write)."""
    body = payload or {}
    email_ids = body.get("email_ids")
    if isinstance(email_ids, str):
        email_ids = [part.strip() for part in email_ids.split(",") if part.strip()]
    if email_ids is not None and not isinstance(email_ids, list):
        return (400, {"ok": False, "error_kind": "bad_request",
                      "message": "email_ids must be a list."})
    try:
        limit = int(body.get("limit") or 12)
    except (TypeError, ValueError):
        limit = 12
    limit = max(1, min(limit, 50))
    try:
        from runtime import calendar_approval, calendar_proposal, calendar_store

        machine = calendar_approval.ApprovalMachine(calendar_store.CalendarStore())
        result = calendar_proposal.propose_from_archive(
            machine, limit=limit, email_ids=email_ids
        )
    except Exception as exc:  # noqa: BLE001
        return (503, {"ok": False,
                      "error_kind": errors.KIND_CALENDAR_UNAVAILABLE,
                      "message": errors.render(errors.KIND_CALENDAR_UNAVAILABLE),
                      "detail": type(exc).__name__})
    return (200, result)


def handle_calendar_decision(payload: Optional[JsonBody] = None) -> Tuple[int, JsonBody]:
    """approve / reject / ask -- the only path that can reach a write.

    The endpoint requires a session issued by ``POST /web/session``.  That
    is not a user identity (the demo has no password by design), but it
    makes the decision path reachable only from a page this process handed
    a session to, and it stops a caller from choosing its own actor name.
    """
    body = payload or {}
    session_id = str(body.get("session_id") or "").strip()
    if not session_id or not web_guard.session_known(session_id):
        return (401, {
            "ok": False,
            "error_kind": "session_required",
            "message": "This action needs a page session; please refresh the page and try again.",
        })
    proposal_id = str(body.get("proposal_id") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    # The actor is not taken from the request: a browser could type any
    # name.  The audit records the demo role plus the authenticated
    # session, which is what this build can actually prove.
    actor = "reviewer"
    reason = str(body.get("reason") or "").strip()
    question = str(body.get("question") or "").strip()
    if not proposal_id:
        return (400, {"ok": False, "error_kind": "bad_request",
                      "message": "The proposal id is missing."})
    if action not in ("approve", "reject", "ask"):
        return (400, {"ok": False, "error_kind": "bad_request",
                      "message": "action must be approve / reject / ask."})
    try:
        machine = calendar_service()
        if action == "approve":
            result = machine.approve(proposal_id, actor=actor)
        elif action == "reject":
            result = machine.reject(proposal_id, reason=reason, actor=actor)
        else:
            result = machine.ask(proposal_id, question=question, actor=actor)
        audit = machine.audit()
    except Exception as exc:  # noqa: BLE001
        return (503, {"ok": False,
                      "error_kind": errors.KIND_CALENDAR_UNAVAILABLE,
                      "message": errors.render(errors.KIND_CALENDAR_UNAVAILABLE),
                      "detail": type(exc).__name__})
    error = str(result.get("error", ""))
    if error == "not found":
        status = 404
    elif error in ("invalid transition", "empty question"):
        status = 409 if error == "invalid transition" else 400
    elif result.get("ok"):
        status = 200
    else:
        status = 503
    payload = {
        "ok": bool(result.get("ok")),
        "action": action,
        "result": result,
        "audit": audit,
        "backend_note": calendar_store_note(),
    }
    if result.get("proposal") is not None:
        proposal = result.get("proposal")
        payload["proposal"] = proposal
        if isinstance(proposal, dict):
            payload["proposal_summary"] = _proposal_summary(proposal)
    return (status, payload)


# ---------------------------------------------------------------------------
# push ledger (page C)
# ---------------------------------------------------------------------------


def handle_ledger_entries(query: Optional[Dict[str, Any]] = None) -> Tuple[int, JsonBody]:
    from runtime import push_ledger

    tier = _query_value(query, "tier")
    if tier and tier not in push_ledger.TIERS:
        return (400, {"ok": False, "error_kind": "bad_request",
                      "message": "tier must be urgent / important / promotions."})
    try:
        limit = int(_query_value(query, "limit") or 200)
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(limit, 500))
    ledger = push_ledger.PushLedger()
    summary = ledger.summary()
    # The summary is an internal diagnostic; its ``path`` is an absolute
    # server path and must never reach a public response.
    summary.pop("path", None)
    return (200, {
        "ok": True,
        "entries": ledger.entries(tier=tier or None, limit=limit),
        "summary": summary,
        "tier": tier or "",
    })


def handle_ledger_correct(payload: Optional[JsonBody] = None) -> Tuple[int, JsonBody]:
    from runtime import push_ledger

    body = payload or {}
    entry_id = str(body.get("entry_id") or "").strip()
    tier = str(body.get("tier") or "").strip().lower()
    actor = str(body.get("actor") or "reviewer").strip() or "reviewer"
    if not entry_id:
        return (400, {"ok": False, "error_kind": "bad_request",
                      "message": "The ledger entry id is missing."})
    ledger = push_ledger.PushLedger()
    result = ledger.correct(entry_id, tier, actor=actor)
    if result.get("ok"):
        return (200, {"ok": True, "entry": result.get("entry"),
                      "summary": ledger.summary()})
    error = str(result.get("error", ""))
    status = 404 if error == "not found" else 400
    return (status, {"ok": False, "error_kind": "bad_request",
                     "message": result.get("message", "")})


# ---------------------------------------------------------------------------
# routing helpers used by runtime/server.py
# ---------------------------------------------------------------------------

GET_ROUTES = (
    "/",
    "/web/calendar",
    "/web/calendar/api/state",
    "/web/calendar/api/proposal",
    "/web/ledger",
    "/web/ledger/api/entries",
    "/web/turn",
    "/web/transcript",
    "/web/transcript.txt",
    "/web/health",
)

POST_ROUTES = (
    "/web/session",
    "/web/chat",
    "/web/calendar/api/propose",
    "/web/calendar/api/decision",
    "/web/ledger/api/correct",
)


def handle_get(path: str, query: Optional[Dict[str, Any]] = None) -> Optional[Response]:
    """Answer a GET, or return ``None`` when the path is not ours."""
    if not web_enabled():
        return None
    from runtime import web_page

    if path == "/":
        return _text_response(200, web_page.index_html(), "text/html; charset=utf-8")
    if path == "/web/calendar":
        return _text_response(200, web_page.calendar_html(), "text/html; charset=utf-8")
    if path == "/web/ledger":
        return _text_response(200, web_page.ledger_html(), "text/html; charset=utf-8")
    if path == "/web/calendar/api/state":
        status, payload = handle_calendar_state()
        return _json_response(status, payload)
    if path == "/web/calendar/api/proposal":
        status, payload = handle_calendar_detail(query)
        return _json_response(status, payload)
    if path == "/web/ledger/api/entries":
        status, payload = handle_ledger_entries(query)
        return _json_response(status, payload)
    if path == "/web/health":
        status, payload = handle_health()
        return _json_response(status, payload)
    if path == "/web/turn":
        status, payload = handle_turn(query)
        return _json_response(status, payload)
    if path == "/web/transcript":
        status, payload = handle_transcript(query)
        return _json_response(status, payload)
    if path == "/web/transcript.txt":
        status, text = handle_transcript_text(query)
        filename = "aisc-transcript-%s.txt" % (_query_value(query, "session_id") or "session")
        return _text_response(status, text, headers={
            "Content-Disposition": 'attachment; filename="%s"' % filename,
        })
    return None


def handle_post(path: str, payload: Optional[JsonBody] = None) -> Optional[Response]:
    """Answer a POST, or return ``None`` when the path is not ours."""
    if not web_enabled():
        return None
    if path == "/web/session":
        return _json_response(200, handle_session(payload))
    if path == "/web/chat":
        status, answer = handle_chat(payload)
        return _json_response(status, answer)
    if path == "/web/calendar/api/propose":
        status, answer = handle_calendar_propose(payload)
        return _json_response(status, answer)
    if path == "/web/calendar/api/decision":
        status, answer = handle_calendar_decision(payload)
        return _json_response(status, answer)
    if path == "/web/ledger/api/correct":
        status, answer = handle_ledger_correct(payload)
        return _json_response(status, answer)
    return None


# ---------------------------------------------------------------------------
# self test
# ---------------------------------------------------------------------------


def _selftest() -> int:
    """Offline self test: a real server on 127.0.0.1, a fake model."""
    import shutil
    import tempfile
    import urllib.error
    import urllib.request

    failures: List[str] = []

    def check(name: str, condition: bool, detail: str = "") -> bool:
        status = "PASS" if condition else "FAIL"
        if detail:
            print("  [%s] %s -- %s" % (status, name, detail))
        else:
            print("  [%s] %s" % (status, name))
        if not condition:
            failures.append(name)
        return bool(condition)

    tmp_root = tempfile.mkdtemp(
        prefix="aisc_web_api_selftest_", dir=os.path.join(PROJECT_ROOT, "tmp")
    )
    old_env = {
        key: os.environ.get(key)
        for key in (
            "AISC_STATE_DIR",
            "AISC_WEB_SESSIONS_DIR",
            "AISC_ARCHIVE_DIR",
            "AISC_KB_INDEX_DIR",
            "AISC_CALENDAR_DIR",
            "AISC_PUSH_DIR",
            "AISC_PUSH_ARCHIVE_DIR",
            "AISC_WEB_RATE_PER_SESSION_PER_MIN",
            "AISC_WEB_RATE_GLOBAL_PER_MIN",
        )
    }
    # The state directory has to be redirected before the server module is
    # imported: it creates its dedupe table at import time.
    os.environ["AISC_STATE_DIR"] = os.path.join(tmp_root, "state")
    os.environ["AISC_WEB_SESSIONS_DIR"] = os.path.join(tmp_root, "web_sessions")

    archive_dir = os.path.join(tmp_root, "archive")
    os.makedirs(archive_dir)
    with open(os.path.join(archive_dir, "emails.jsonl"), "w", encoding="utf-8") as handle:
        for row in (
            {
                "id": "m11-00121", "date": "2026-11-27T09:12:00",
                "subject": "Invoice 2026-003 payment due",
                "from": "Metro Bank <billing@example.com>", "to": "student@example.edu",
                "cc": "", "category": "finance", "category_zh": "财务交易与账单",
                "source": "outlook", "has_attachment": False,
                "body_md": "Your invoice for 120.00 USD is due on 30 November 2026.",
            },
            {
                "id": "m11-00122", "date": "2026-11-27T08:00:00",
                "subject": "Hostel allocation -- accept or decline by 3 December 2026",
                "from": "Housing Office <housing@example.edu>", "to": "student@example.edu",
                "cc": "", "category": "admin", "category_zh": "行政后勤与安全",
                "source": "gmail", "has_attachment": False,
                "body_md": "Accept or decline the offer before 3 December 2026.",
            },
        ):
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.environ["AISC_ARCHIVE_DIR"] = archive_dir
    os.environ["AISC_KB_INDEX_DIR"] = os.path.join(tmp_root, "index")
    os.environ["AISC_CALENDAR_DIR"] = os.path.join(tmp_root, "calendar")
    os.environ["AISC_PUSH_DIR"] = os.path.join(tmp_root, "push")
    os.environ["AISC_PUSH_ARCHIVE_DIR"] = archive_dir

    def restore_env() -> None:
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    try:
        from runtime.server import build_server

        server = build_server(host="127.0.0.1", port=0)
        host, port = server.server_address[0], server.server_address[1]
        base = "http://%s:%d" % (host, port)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        time.sleep(0.2)

        def request(method: str, path: str, body: Optional[bytes] = None,
                    content_type: str = "application/json"
                    ) -> Tuple[int, str, Dict[str, str]]:
            req = urllib.request.Request(base + path, data=body, method=method)
            if body is not None:
                req.add_header("Content-Type", content_type)
            try:
                with urllib.request.urlopen(req, timeout=20) as response:
                    text = response.read().decode("utf-8", "replace")
                    headers = {k.lower(): v for k, v in response.headers.items()}
                    return (response.status, text, headers)
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", "replace")
                headers = {k.lower(): v for k, v in exc.headers.items()}
                return (exc.code, text, headers)

        def get_json(path: str) -> Tuple[int, Dict[str, Any]]:
            status, text, _ = request("GET", path)
            try:
                return (status, json.loads(text))
            except ValueError:
                return (status, {"_raw": text})

        def post_json(path: str, payload: Any) -> Tuple[int, Dict[str, Any]]:
            status, text, _ = request(
                "POST", path, json.dumps(payload).encode("utf-8")
            )
            try:
                return (status, json.loads(text))
            except ValueError:
                return (status, {"_raw": text})

        # W1: the page itself.
        status, html, headers = request("GET", "/")
        check("GET / answers 200", status == 200, str(status))
        check("GET / is html", "text/html" in headers.get("content-type", ""),
              headers.get("content-type", ""))
        check("the page names the product", "AISC-Email-Helper" in html)
        check("the page names the group", "Group 8" in html)

        # W3: the red line -- zero external resources.
        check("the page has no absolute url",
              "http://" not in html and "https://" not in html)
        check("the page has no external script", "<script src" not in html.lower())
        check("the page has no external stylesheet", "<link" not in html.lower())

        # W4: the red line -- no gate.  The expected code is read from the
        # access module, never spelled out in this file or in a check name.
        from runtime import access as access_mod

        expected_code = access_mod.current_code()
        for word in ("access code", "login", "password", "sign in"):
            check("the page does not mention %r" % word, word not in html.lower())
        check("the page does not mention the access code",
              expected_code not in html)

        # W2: the other two pages share the frame.
        for path in ("/web/calendar", "/web/ledger"):
            status2, html2, _ = request("GET", path)
            check("GET %s answers 200" % path, status2 == 200, str(status2))
            check("GET %s has the same top bar" % path,
                  "AISC-Email-Helper" in html2 and "Group 8" in html2)

        # W5: a random session per visit.
        status3, first = post_json("/web/session", {})
        status4, second = post_json("/web/session", {})
        check("POST /web/session answers 200", status3 == 200, str(status3))
        check("the session has an id", bool(first.get("session_id")), str(first))
        check("two sessions differ",
              first.get("session_id") != second.get("session_id"))
        check("the session carries the window state", "window" in first)

        # W6/W7: a question, answered in the background.
        def scripted_model(messages, system=None, tools=None, max_tokens=None,
                           timeout=None, model=None):
            calls = getattr(scripted_model, "calls", 0)
            scripted_model.calls = calls + 1
            if calls == 0:
                return {"content": [{
                    "type": "tool_use", "id": "t1", "name": "kb_call",
                    "input": {"query": "invoice", "days": 30},
                }]}
            return {"content": [{
                "type": "text",
                "text": "有一封账单邮件，11 月 30 日到期（m11-00121）。",
            }]}

        set_model_call(scripted_model)
        session_id = str(first.get("session_id"))
        started = time.monotonic()
        status5, chat = post_json("/web/chat", {"session_id": session_id, "text": "有什么账单要付？"})
        elapsed = time.monotonic() - started
        check("POST /web/chat answers 202", status5 == 202, str(status5))
        check("the answer comes with a turn id", bool(chat.get("turn_id")), str(chat))
        check("the first byte is fast", elapsed < 1.0, "%.3fs" % elapsed)

        turn_id = str(chat.get("turn_id"))
        payload: Dict[str, Any] = {}
        for _ in range(60):
            status6, payload = get_json(
                "/web/turn?session_id=%s&turn_id=%s" % (session_id, turn_id)
            )
            if payload.get("status") != "running":
                break
            time.sleep(0.2)
        check("the turn finishes", payload.get("status") == "done", str(payload.get("status")))
        check("the reply is not empty", bool(payload.get("reply")), str(payload.get("reply"))[:120])
        evidence = payload.get("evidence") or []
        check("the turn has evidence", len(evidence) >= 1, str(evidence)[:200])
        if evidence:
            for field in ("id", "subject", "date", "from"):
                check("the evidence carries %s" % field, bool(evidence[0].get(field)),
                      str(evidence[0]))
        check("the turn cites the mail", "m11-00121" in (payload.get("reply") or ""),
              str(payload.get("reply"))[:200])
        check("the citation list has the id",
              any((item.get("id") if isinstance(item, dict) else item) == "m11-00121"
                  for item in (payload.get("citations") or [])),
              str(payload.get("citations")))

        # W8: the transcript export.
        status7, text7, headers7 = request(
            "GET", "/web/transcript.txt?session_id=%s" % session_id
        )
        check("the export answers 200", status7 == 200, str(status7))
        check("the export is an attachment",
              "attachment" in headers7.get("content-disposition", ""),
              headers7.get("content-disposition", ""))
        check("the export has the query", "有什么账单要付？" in text7, text7[:200])
        check("the export has the hit id", "m11-00121" in text7, text7[:300])
        check("the export has the actual reply",
              "有一封账单邮件" in text7, text7[:300])

        status8, transcript, _ = request("GET", "/web/transcript?session_id=%s" % session_id)
        check("the transcript json answers 200", status8 == 200, str(status8))
        try:
            parsed = json.loads(transcript)
            check("the transcript has one round", len(parsed.get("turns", [])) == 1,
                  str(parsed.get("turns"))[:200])
        except ValueError:
            check("the transcript is json", False, transcript[:120])

        # W9: a very long question.
        status9, long_chat = post_json(
            "/web/chat", {"session_id": session_id, "text": "字" * 10000}
        )
        check("a long question is accepted", status9 == 202, str(status9))

        # W10: markup in the question comes back as text.
        status10, script_chat = post_json(
            "/web/chat",
            {"session_id": session_id, "text": "<script>alert(1)</script>"},
        )
        check("a question with markup is accepted", status10 == 202, str(status10))
        script_turn = str(script_chat.get("turn_id"))
        script_payload: Dict[str, Any] = {}
        for _ in range(60):
            _, script_payload = get_json(
                "/web/turn?session_id=%s&turn_id=%s" % (session_id, script_turn)
            )
            if script_payload.get("status") != "running":
                break
            time.sleep(0.2)
        check("the markup is not turned into html",
              "<html" not in json.dumps(script_payload).lower())
        check("the question is kept verbatim",
              "<script>alert(1)</script>" in (script_payload.get("question") or ""),
              str(script_payload.get("question")))

        # W11: five questions at once in one session.  The rate limit is
        # lifted for this check so it measures concurrency, not the limit.
        os.environ["AISC_WEB_RATE_PER_SESSION_PER_MIN"] = "100"
        os.environ["AISC_WEB_RATE_GLOBAL_PER_MIN"] = "100"
        web_guard.set_guard(web_guard.Guard())
        # The guard holds the issued-session table, so replacing it makes
        # the old id unknown.  A real page keeps its guard for the process
        # lifetime; the test re-issues one to mirror that.
        _, reissued = post_json("/web/session", {})
        session_id = str(reissued.get("session_id"))
        turn_ids = []
        for index in range(5):
            _, one = post_json(
                "/web/chat", {"session_id": session_id, "text": "并发问题 %d" % index}
            )
            turn_ids.append(one.get("turn_id"))
        check("five concurrent questions all get an id",
              all(turn_ids) and len(set(turn_ids)) == 5, str(turn_ids))

        # W12: a question without text.
        status12, empty = post_json("/web/chat", {"session_id": session_id})
        check("a missing question answers 400", status12 == 400, str(status12))
        check("the refusal is readable", bool(empty.get("message")), str(empty))
        check("the refusal names no internal thing",
              not errors.forbidden_hits(json.dumps(empty, ensure_ascii=False)),
              json.dumps(empty, ensure_ascii=False))

        # W13: a body that is not json.
        status13, raw13, _ = request("POST", "/web/chat", b"not json at all")
        check("a broken body answers 400", status13 == 400, str(status13))
        check("the broken body gets a readable answer", "message" in raw13, raw13[:120])

        # W14: an unknown turn.
        status14, unknown = get_json(
            "/web/turn?session_id=%s&turn_id=t-nope" % session_id
        )
        check("an unknown turn answers 404", status14 == 404, str(status14))
        check("the unknown turn gets a readable answer",
              bool(unknown.get("message")), str(unknown))

        # W15: an unknown path.
        status15, missing, _ = request("GET", "/whatever")
        check("an unknown path answers 404", status15 == 404, str(status15))
        try:
            parsed15 = json.loads(missing)
            check("the unknown path answers in json",
                  parsed15.get("ok") is False and parsed15.get("error") == "not found",
                  missing[:120])
        except ValueError:
            check("the unknown path answers in json", False, missing[:120])

        # W16: the model fails.
        def failing_model(messages, system=None, tools=None, max_tokens=None,
                          timeout=None, model=None):
            from runtime import llm

            raise llm.LLMError("secret detail /Users/USER/x")

        set_model_call(failing_model)
        _, failed_chat = post_json("/web/chat", {"session_id": session_id, "text": "boom"})
        failed_payload: Dict[str, Any] = {}
        for _ in range(60):
            _, failed_payload = get_json(
                "/web/turn?session_id=%s&turn_id=%s"
                % (session_id, failed_chat.get("turn_id"))
            )
            if failed_payload.get("status") != "running":
                break
            time.sleep(0.2)
        check("a failed model is an error turn",
              failed_payload.get("status") == "error",
              str(failed_payload.get("status")))
        check("the failure is classified",
              failed_payload.get("error_kind") == "model_failed",
              str(failed_payload.get("error_kind")))
        reply16 = str(failed_payload.get("reply") or "")
        check("the reply is human wording", "Something went wrong on my side" in reply16, reply16[:120])
        for word in ("Traceback", "Exception", "/Users/", "secret detail"):
            check("the reply hides %r" % word, word not in reply16, reply16[:160])

        # W17: the archive has no match.
        def no_match_model(messages, system=None, tools=None, max_tokens=None,
                           timeout=None, model=None):
            calls = getattr(no_match_model, "calls", 0)
            no_match_model.calls = calls + 1
            if calls == 0:
                return {"content": [{
                    "type": "tool_use", "id": "t9", "name": "kb_call",
                    "input": {"query": "zzzznotfoundzzz", "days": 30},
                }]}
            return {"content": [{"type": "text", "text": "I did not find any relevant mail."}]}

        set_model_call(no_match_model)
        _, empty_chat = post_json(
            "/web/chat", {"session_id": session_id, "text": "找一封不存在的邮件"}
        )
        empty_payload: Dict[str, Any] = {}
        for _ in range(60):
            _, empty_payload = get_json(
                "/web/turn?session_id=%s&turn_id=%s"
                % (session_id, empty_chat.get("turn_id"))
            )
            if empty_payload.get("status") != "running":
                break
            time.sleep(0.2)
        reply17 = str(empty_payload.get("reply") or "")
        check("no result is stated plainly", "did not find" in reply17, reply17[:160])
        check("no result gives a keyword hint",
              "关键词" in reply17 or "keyword" in reply17, reply17[:200])
        check("no result cites nothing",
              "m11-00121" not in reply17, reply17[:200])
        check("no result has no evidence",
              not empty_payload.get("evidence"), str(empty_payload.get("evidence")))

        # W18: the index cannot be built.
        os.environ["AISC_KB_INDEX_DIR"] = os.path.join(tmp_root, "no-such-dir")
        os.chmod(tmp_root, 0o500)

        def broken_index_model(messages, system=None, tools=None, max_tokens=None,
                               timeout=None, model=None):
            calls = getattr(broken_index_model, "calls", 0)
            broken_index_model.calls = calls + 1
            if calls == 0:
                return {"content": [{
                    "type": "tool_use", "id": "t7", "name": "kb_call",
                    "input": {"query": "invoice", "days": 30},
                }]}
            return {"content": [{"type": "text", "text": "查不到。"}]}

        set_model_call(broken_index_model)
        _, broken_chat = post_json(
            "/web/chat", {"session_id": session_id, "text": "索引坏了"}
        )
        broken_payload: Dict[str, Any] = {}
        for _ in range(60):
            _, broken_payload = get_json(
                "/web/turn?session_id=%s&turn_id=%s"
                % (session_id, broken_chat.get("turn_id"))
            )
            if broken_payload.get("status") != "running":
                break
            time.sleep(0.2)
        os.chmod(tmp_root, 0o700)
        check("a broken index does not crash the turn",
              broken_payload.get("status") in ("done", "error"),
              str(broken_payload.get("status")))
        check("a broken index is reported as a tool failure",
              broken_payload.get("error_kind") == "tool_failed",
              str(broken_payload.get("error_kind")))
        check("a broken index says the service is unavailable",
              "service is temporarily unavailable" in str(broken_payload.get("reply") or ""),
              str(broken_payload.get("reply"))[:160])
        check("a broken index does not leak a path",
              "no-such-dir" not in json.dumps(broken_payload, ensure_ascii=False),
              json.dumps(broken_payload, ensure_ascii=False)[:200])

        # The health endpoint.
        status17, health, _ = request("GET", "/web/health")
        check("the health endpoint answers 200", status17 == 200, str(status17))
        check("the health endpoint reports the window", "window" in health, str(health)[:200])
        check("the health endpoint names no tool",
              not errors.forbidden_hits(json.dumps(health, ensure_ascii=False)),
              json.dumps(health, ensure_ascii=False)[:200])

        # ---------------------------------------------------------- page B
        status20, state20 = get_json("/web/calendar/api/state")
        check("the calendar state answers 200", status20 == 200, str(status20))
        check("the audit starts at 0 unapproved writes",
              state20.get("audit", {}).get("unapproved_writes") == 0,
              str(state20.get("audit")))
        check("the page says local demo, not Google",
              "local demo calendar" in str(state20.get("backend_note", "")),
              str(state20.get("backend_note"))[:120])

        status21, proposed21 = post_json(
            "/web/calendar/api/propose",
            {"email_ids": ["m11-00121", "m11-00122"], "limit": 5},
        )
        check("propose from the real archive answers 200", status21 == 200,
              str(status21))
        check("propose created two proposals",
              proposed21.get("proposed_count") == 2,
              str(proposed21.get("proposed_count")))
        proposals21 = {item.get("source_email_id"): item
                       for item in proposed21.get("proposed", [])}
        invoice_id = str(proposals21.get("m11-00121", {}).get("id", ""))
        hostel_id = str(proposals21.get("m11-00122", {}).get("id", ""))
        check("the proposals carry their source mail ids",
              bool(invoice_id) and bool(hostel_id),
              "%s %s" % (invoice_id, hostel_id))

        status22, detail22 = get_json(
            "/web/calendar/api/proposal?id=%s" % invoice_id
        )
        check("the proposal detail answers 200", status22 == 200, str(status22))
        proposal22 = detail22.get("proposal", {})
        check("the detail carries the original email body",
              "invoice" in str(proposal22.get("source_email", {}).get("body_md", "")).lower(),
              str(proposal22.get("source_email", {}).get("body_md", ""))[:120])
        check("the detail carries field-level source spans",
              bool(proposal22.get("fields"))
              and all(field.get("source_span") for field in proposal22["fields"]),
              str(proposal22.get("fields"))[:200])
        check("the proposal is still proposed",
              proposal22.get("status") == "proposed",
              str(proposal22.get("status")))

        _, state_before = get_json("/web/calendar/api/state")
        check("nothing is written before approval",
              state_before.get("events") == [],
              str(state_before.get("events")))
        check("the write log is empty before approval",
              state_before.get("audit", {}).get("writes") == 0,
              str(state_before.get("audit")))

        status23, approved23 = post_json(
            "/web/calendar/api/decision",
            {"proposal_id": invoice_id, "action": "approve",
             "session_id": session_id},
        )
        check("approve answers 200", status23 == 200, str(status23))
        check("approve reports written",
              approved23.get("result", {}).get("proposal", {}).get("status") == "written",
              str(approved23.get("result", {}).get("proposal", {}).get("status")))
        check("approve returns the event",
              bool(approved23.get("result", {}).get("event", {}).get("id")),
              str(approved23.get("result", {}).get("event")))
        check("the audit shows one write and zero unapproved",
              approved23.get("audit", {}).get("writes") == 1
              and approved23.get("audit", {}).get("unapproved_writes") == 0,
              str(approved23.get("audit")))

        _, state_after = get_json("/web/calendar/api/state")
        check("exactly one event exists after approval",
              len(state_after.get("events", [])) == 1,
              str(len(state_after.get("events", []))))
        check("the event points at the approved proposal",
              state_after.get("events", [{}])[0].get("approved_ref") == invoice_id)

        status24, again24 = post_json(
            "/web/calendar/api/decision",
            {"proposal_id": invoice_id, "action": "approve",
             "session_id": session_id},
        )
        check("repeated approve answers 200", status24 == 200, str(status24))
        check("repeated approve is idempotent",
              again24.get("result", {}).get("idempotent") is True,
              str(again24.get("result", {}).get("idempotent")))
        _, state_repeat = get_json("/web/calendar/api/state")
        check("repeated approve does not add an event",
              len(state_repeat.get("events", [])) == 1,
              str(len(state_repeat.get("events", []))))
        check("repeated approve does not add a write log line",
              state_repeat.get("audit", {}).get("writes") == 1,
              str(state_repeat.get("audit", {}).get("writes")))

        status25, rejected25 = post_json(
            "/web/calendar/api/decision",
            {"proposal_id": hostel_id, "action": "reject", "reason": "not mine",
             "session_id": session_id},
        )
        check("reject answers 200", status25 == 200, str(status25))
        check("reject leaves the proposal rejected",
              rejected25.get("proposal_summary", {}).get("status") == "rejected",
              str(rejected25.get("proposal_summary", {}).get("status")))
        status26, refused26 = post_json(
            "/web/calendar/api/decision",
            {"proposal_id": hostel_id, "action": "approve",
             "session_id": session_id},
        )
        check("approving a rejected proposal answers 409", status26 == 409,
              str(status26))
        check("approving a rejected proposal writes nothing",
              refused26.get("audit", {}).get("writes") == 1,
              str(refused26.get("audit", {})))
        status26b, refused26b = post_json(
            "/web/calendar/api/decision",
            {"proposal_id": hostel_id, "action": "reject"},
        )
        check("a decision without a session is refused", status26b == 401,
              str(status26b))
        check("the session-less refusal writes nothing",
              refused26b.get("ok") is False
              and refused26b.get("error_kind") == "session_required",
              str(refused26b)[:160])

        status27, proposed27 = post_json(
            "/web/calendar/api/propose",
            {"email_ids": ["m11-00121", "m11-00122"], "limit": 5},
        )
        check("a second propose does not duplicate", status27 == 200
              and proposed27.get("proposed_count") == 0,
              str(proposed27.get("proposed_count")))

        # ---------------------------------------------------------- page C
        from runtime import push_ledger as ledger_mod

        fixture_ledger = ledger_mod.PushLedger(
            os.path.join(os.environ["AISC_PUSH_DIR"], "ledger.jsonl")
        )
        fixture_ledger.append({
            "kind": "instant", "tier": "urgent",
            "source_email_ids": ["m11-00121"],
            "subjects": ["Invoice 2026-003 payment due"],
            "groups": [{"key": "billing@example.com", "count": 1,
                        "email_ids": ["m11-00121"]}],
            "generated_at": "2026-11-28T09:00:00",
            "arrived_at": "2026-11-28T08:59:58",
            "latency_ms": 1500,
            "channel": "ledger_only",
            "coverage": {"mail_date_min": "2026-11-27T09:12:00",
                         "mail_date_max": "2026-11-27T09:12:00"},
        })
        fixture_ledger.append({
            "kind": "digest", "tier": "important",
            "source_email_ids": ["m11-00121", "m11-00122"],
            "subjects": ["Invoice", "Hostel"],
            "groups": [{"key": "billing@example.com", "count": 2,
                        "email_ids": ["m11-00121", "m11-00122"]}],
            "generated_at": "2026-11-28T09:01:00",
            "arrived_at": "2026-11-28T09:00:00",
            "latency_ms": 60000,
            "channel": "ledger_only",
            "coverage": {"mail_date_min": "2026-11-27T08:00:00",
                         "mail_date_max": "2026-11-27T09:12:00"},
        })
        status30, entries30 = get_json("/web/ledger/api/entries")
        check("the ledger API answers 200", status30 == 200, str(status30))
        check("the ledger API returns both entries",
              len(entries30.get("entries", [])) == 2,
              str(len(entries30.get("entries", []))))
        check("the ledger summary counts the tiers",
              entries30.get("summary", {}).get("tier_counts", {}).get("urgent") == 1
              and entries30.get("summary", {}).get("tier_counts", {}).get("important") == 1,
              str(entries30.get("summary", {}).get("tier_counts")))
        check("the ledger summary sees the folded group",
              entries30.get("summary", {}).get("folded_groups") == 1,
              str(entries30.get("summary", {}).get("folded_groups")))
        digest_entry = [entry for entry in entries30.get("entries", [])
                        if entry.get("kind") == "digest"][0]
        status31, corrected31 = post_json(
            "/web/ledger/api/correct",
            {"entry_id": digest_entry.get("id"), "tier": "promotions"},
        )
        check("one-tap correction answers 200", status31 == 200, str(status31))
        check("the correction is logged",
              corrected31.get("entry", {}).get("corrections", [{}])[0].get("from")
              == "important",
              str(corrected31.get("entry", {}).get("corrections")))
        status32, entries32 = get_json("/web/ledger/api/entries?tier=promotions")
        check("the corrected entry moves tier", status32 == 200
              and len(entries32.get("entries", [])) == 1,
              str(entries32.get("entries"))[:120])
        status33, bad33 = post_json(
            "/web/ledger/api/correct",
            {"entry_id": digest_entry.get("id"), "tier": "nonsense"},
        )
        check("a bad tier is refused", status33 == 400, str(status33))

        # The rate limit: a readable refusal, not an empty 5xx page.
        os.environ["AISC_WEB_RATE_PER_SESSION_PER_MIN"] = "2"
        os.environ["AISC_WEB_RATE_GLOBAL_PER_MIN"] = "2"
        web_guard.set_guard(web_guard.Guard())
        codes = []
        for index in range(4):
            code, _ = post_json(
                "/web/chat", {"session_id": "s-limit", "text": "问题 %d" % index}
            )
            codes.append(code)
        check("the rate limit answers 429", 429 in codes, str(codes))
        os.environ.pop("AISC_WEB_RATE_PER_SESSION_PER_MIN", None)
        os.environ.pop("AISC_WEB_RATE_GLOBAL_PER_MIN", None)
        web_guard.set_guard(web_guard.Guard())

        set_model_call(None)
        server.shutdown()
        server.server_close()
    finally:
        set_model_call(None)
        set_tool_dispatch(None)
        restore_env()
        shutil.rmtree(tmp_root, ignore_errors=True)

    print("")
    if failures:
        print("SELFTEST FAILED: %d checks failed" % len(failures))
        return 1
    print("SELFTEST OK")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(argv or [])
    if "--selftest" in argv:
        return _selftest()
    print(json.dumps(handle_health()[1], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    # Always run the *canonical* module, not this copy of the file.
    # Running the file directly would create a second copy of the module
    # (as __main__), and the server imports the first one -- so a seam set
    # here (the fake model of the self test) would never reach it.
    import runtime.web_api as _web_api

    sys.exit(_web_api.main(sys.argv[1:]))
