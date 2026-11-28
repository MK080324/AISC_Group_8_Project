"""The web transcript: a readable view of what actually happened, plus an export.

Two things live here:

* :func:`turn_view` -- the jsonl records of a session turned into "rounds"
  (question, what was looked up, what came back, what was answered).  This
  is what the page shows and what the reviewers read.
* :func:`export_text` -- the same thing as plain text, for printing and for
  the "query / expected output / actual reply" triple the acceptance list
  asks for.

The web session directory is **separate** from the Telegram one
(``state/sessions``).  Two reasons: the service wipes ``state/sessions`` on
every restart (that is the prototype's factory-reset behaviour and we are
not changing it), and a reviewer must still be able to read the transcript
after a restart.  The web sessions also never mix with the Telegram
evidence that Task2 produced.
"""

import os
import sys
import threading
from typing import Any, Dict, List, Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from runtime import config, errors  # noqa: E402
from runtime.session import SessionStore  # noqa: E402

# The prefix of the line the web layer appends to every archive search
# result.  It carries the id of every mail that was hit, so the transcript
# keeps the source even though the search tool itself does not print ids.
SOURCE_PREFIX = "[source]"

# Public labels for the internal tool names.  The transcript is a public
# view: it must not name the runtime's tools (NFR 5.2 / security check).
_PUBLIC_TOOL_NAMES = {
    "kb_call": "archive search",
    "google_bridge": "external bridge",
    "tg_call": "send message",
}


def _public_tool_name(name: Any) -> str:
    return _PUBLIC_TOOL_NAMES.get(str(name or ""), "tool")

DEFAULT_SESSIONS_DIR = os.path.join(
    os.path.expanduser("~"), ".aisc", "state", "web_sessions"
)

_store_lock = threading.Lock()
_store: Optional[SessionStore] = None


def sessions_dir() -> str:
    """Where the web sessions live."""
    override = config.get("AISC_WEB_SESSIONS_DIR")
    if override:
        return os.path.expanduser(str(override))
    return DEFAULT_SESSIONS_DIR


def session_store() -> SessionStore:
    """The process-wide store for web sessions."""
    global _store
    with _store_lock:
        if _store is None:
            _store = SessionStore(sessions_dir=sessions_dir())
        return _store


def chat_id_for(session_id: str) -> str:
    """The virtual chat id used for a web session.

    The ``web-`` prefix makes the two channels tellable apart at a glance
    (``session_key`` appends a hash, so the file names never collide).
    """
    return "web-%s" % (session_id or "anonymous")


def _records_for(session_id: str) -> List[Dict[str, Any]]:
    """Every stored record of one web session."""
    if not session_id:
        return []
    try:
        return session_store().read_messages(chat_id_for(session_id))
    except Exception:  # noqa: BLE001 -- a broken store must not kill the page
        return []


def _parse_source_lines(text: str) -> List[Dict[str, str]]:
    """Pull the ``[source] id | date | subject`` lines out of a tool result."""
    found: List[Dict[str, str]] = []
    if not text or not isinstance(text, str):
        return found
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith(SOURCE_PREFIX):
            continue
        parts = [part.strip() for part in stripped[len(SOURCE_PREFIX):].split("|")]
        if not parts or not parts[0]:
            continue
        entry = {"id": parts[0], "date": "", "subject": ""}
        if len(parts) > 1:
            entry["date"] = parts[1]
        if len(parts) > 2:
            entry["subject"] = parts[2]
        found.append(entry)
    return found


def evidence_from_records(records: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Every mail that was hit during these records, in order, deduplicated."""
    found: List[Dict[str, str]] = []
    seen = set()
    for record in records or []:
        if not isinstance(record, dict):
            continue
        content = record.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_result":
                continue
            for entry in _parse_source_lines(str(block.get("content", ""))):
                if entry["id"] in seen:
                    continue
                seen.add(entry["id"])
                found.append(entry)
    return found


def _text_blocks(content: Any) -> List[str]:
    """The text of an assistant message that carries text blocks."""
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    parts: List[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return parts


def turn_view(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group the stored records into rounds.

    A round is one user question plus everything that happened because of
    it: the lookups, their results, and the answer.  The shape is the one
    the page consumes.
    """
    rounds: List[Dict[str, Any]] = []
    by_round: Dict[Any, Dict[str, Any]] = {}

    def bucket(round_index: Any) -> Dict[str, Any]:
        key = round_index if round_index is not None else len(rounds)
        if key not in by_round:
            entry = {
                "round": len(rounds) + 1,
                "question": "",
                "steps": [],
                "reply": "",
                "evidence": [],
                "citations": [],
                "ts": "",
            }
            by_round[key] = entry
            rounds.append(entry)
        return by_round[key]

    for record in records or []:
        if not isinstance(record, dict):
            continue
        role = record.get("role")
        content = record.get("content")
        entry = bucket(record.get("round"))

        if role == "user" and isinstance(content, str):
            if not entry["question"]:
                entry["question"] = content
                entry["ts"] = str(record.get("ts", ""))
            continue

        if role == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    entry["steps"].append({
                        "kind": "tool",
                        "name": _public_tool_name(block.get("name", "")),
                        "input": block.get("input")
                        if isinstance(block.get("input"), dict) else {},
                    })
            continue

        if role == "user" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") != "tool_result":
                    continue
                raw_text = str(block.get("content", ""))
                text = errors.sanitize_tool_text(raw_text)
                step = {
                    "kind": "result",
                    "text": text,
                    "is_error": bool(block.get("is_error")),
                }
                # Attach the result to the lookup it belongs to.
                steps = entry["steps"]
                if steps and steps[-1].get("kind") == "tool":
                    steps[-1]["result"] = text
                    steps[-1]["is_error"] = bool(block.get("is_error"))
                else:
                    steps.append(step)
                for hit in _parse_source_lines(raw_text):
                    entry["evidence"].append(hit)
            continue

        if role == "assistant":
            for text in _text_blocks(content):
                if text.strip():
                    entry["reply"] = text
                    break

    for entry in rounds:
        entry["citations"] = [hit["id"] for hit in entry["evidence"]]
    return rounds


def export_text(session_id: str) -> str:
    """Export one session as readable plain text.

    Every round carries the three parts the acceptance list asks for: the
    question, the expected output (when the caller recorded one), and the
    reply that actually came back.
    """
    store = session_store()
    chat_id = chat_id_for(session_id)
    records = store.read_messages(chat_id)
    rounds = turn_view(records)
    expectations = _read_expectations(session_id)

    lines: List[str] = []
    lines.append("AISC-Email-Helper -- Group 8")
    lines.append("Web transcript")
    lines.append("Session: %s" % (session_id or "(unknown)"))
    lines.append("Turns: %d" % len(rounds))
    lines.append("")

    if not rounds:
        lines.append("(this visit has no conversation yet)")
        return "\n".join(lines) + "\n"

    for entry in rounds:
        lines.append("=" * 72)
        lines.append("Round %d%s" % (entry["round"], "  (%s)" % entry["ts"] if entry.get("ts") else ""))
        lines.append("-" * 72)
        lines.append("Query: %s" % entry.get("question", ""))
        expectation = expectations.get(str(entry["round"]))
        if expectation:
            lines.append("Expected output: %s" % expectation)
        for step in entry.get("steps", []):
            if step.get("kind") != "tool":
                continue
            lines.append("Lookup: %s %s" % (step.get("name", ""), step.get("input", {})))
            result = str(step.get("result", ""))
            if result:
                excerpt = result.strip().splitlines()
                for line in excerpt[:6]:
                    lines.append("    | %s" % line)
                if len(excerpt) > 6:
                    lines.append("    | ... (%d more lines)" % (len(excerpt) - 6))
        lines.append("Hits:")
        if entry.get("evidence"):
            for hit in entry["evidence"]:
                bits = [hit.get("id", "")]
                if hit.get("date"):
                    bits.append(hit.get("date", ""))
                if hit.get("subject"):
                    bits.append(hit.get("subject", ""))
                lines.append("    - %s" % " | ".join(bits))
        else:
            lines.append("    (none)")
        lines.append("Actual reply:")
        reply = entry.get("reply", "") or "(no reply)"
        for line in reply.splitlines():
            lines.append("    %s" % line)
        lines.append("")

    return "\n".join(lines) + "\n"


def _read_expectations(session_id: str) -> Dict[str, str]:
    """Optional per-round expectations recorded for this session.

    The expectations live next to the session file so the export can show
    the "query / expected / actual" triple.  They are optional: a live
    question has no expected output, and the export says so instead of
    inventing one.
    """
    if not session_id:
        return {}
    path = os.path.join(sessions_dir(), "%s.expectations.json" % session_id)
    try:
        import json

        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:  # noqa: BLE001 -- no expectations is the normal case
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items()}


def write_expectations(session_id: str, expectations: Dict[str, str]) -> bool:
    """Record the expected output of each round (used by the test harness)."""
    if not session_id or not expectations:
        return False
    try:
        import json

        os.makedirs(sessions_dir(), exist_ok=True)
        path = os.path.join(sessions_dir(), "%s.expectations.json" % session_id)
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(expectations, handle, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
        return True
    except Exception:  # noqa: BLE001 -- best effort
        return False


# ---------------------------------------------------------------------------
# self test
# ---------------------------------------------------------------------------


def _selftest() -> int:
    """Offline self test: a temporary session directory, no network."""
    import json
    import shutil
    import tempfile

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
        prefix="aisc_web_transcript_selftest_",
        dir=os.path.join(PROJECT_ROOT, "tmp"),
    )
    old_env = os.environ.get("AISC_WEB_SESSIONS_DIR")
    os.environ["AISC_WEB_SESSIONS_DIR"] = os.path.join(tmp_root, "web_sessions")
    global _store
    old_store = _store
    _store = None
    try:
        store = session_store()
        chat_id = chat_id_for("s-test")
        check("the web chat id is prefixed",
              chat_id.startswith("web-"), chat_id)

        store.append_message(chat_id, "user", "最近几天有什么要动手的？", round_index=1)
        store.append_message(chat_id, "assistant", [
            {"type": "tool_use", "id": "t1", "name": "kb_call",
             "input": {"query": "deadline", "days": 3}},
        ], round_index=1)
        store.append_message(chat_id, "user", [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": False,
             "content": "2 match(es)\n[source] m11-00003 | 2026-11-27 | Exam timetable update\n"
                        "[source] m11-00007 | 2026-11-26 | Scholarship deadline\n"
                        "Attachments: /Users/USER/private.pdf"},
        ], round_index=1)
        store.append_message(chat_id, "assistant", "有两件要动手的事。", round_index=1)

        store.append_message(chat_id, "user", "还有吗？", round_index=2)
        store.append_message(chat_id, "assistant", "暂时没有了。", round_index=2)

        records = store.read_messages(chat_id)
        view = turn_view(records)
        check("two rounds are grouped", len(view) == 2, "got %d" % len(view))
        check("round one has the question",
              view[0]["question"] == "最近几天有什么要动手的？", view[0]["question"])
        check("round one has the reply",
              view[0]["reply"] == "有两件要动手的事。", view[0]["reply"])
        check("round one has the lookup",
              len(view[0]["steps"]) == 1 and view[0]["steps"][0]["kind"] == "tool",
              str(view[0]["steps"]))
        check("the public view does not name the internal tool",
              view[0]["steps"][0]["name"] == "archive search",
              str(view[0]["steps"][0].get("name")))
        check("the public view hides absolute paths",
              "/Users/" not in str(view[0]), str(view[0])[:300])
        check("round one has the lookup input",
              view[0]["steps"][0]["input"].get("days") == 3,
              str(view[0]["steps"][0].get("input")))
        check("round one has the hits",
              [hit["id"] for hit in view[0]["evidence"]] == ["m11-00003", "m11-00007"],
              str(view[0]["evidence"]))
        check("the hit carries the subject",
              view[0]["evidence"][0]["subject"] == "Exam timetable update",
              str(view[0]["evidence"][0]))
        check("citations are the hit ids",
              view[0]["citations"] == ["m11-00003", "m11-00007"],
              str(view[0]["citations"]))
        check("round two has its own question",
              view[1]["question"] == "还有吗？", view[1]["question"])
        check("round two has no hits", view[1]["evidence"] == [], str(view[1]["evidence"]))

        # A broken line must not take the rest of the transcript down.
        path = store.paths(chat_id)[0]
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("{not json at all\n")
        view2 = turn_view(store.read_messages(chat_id))
        check("a broken line is skipped", len(view2) == 2, "got %d" % len(view2))

        # The export.
        write_expectations("s-test", {"1": "两件要动手的事"})
        text = export_text("s-test")
        check("the export names the product", "AISC-Email-Helper" in text)
        check("the export names the group", "Group 8" in text)
        check("the export has the query", "Query: 最近几天有什么要动手的？" in text, text[:400])
        check("the export has the expected output",
              "Expected output: 两件要动手的事" in text, text[:400])
        check("the export has the actual reply",
              "有两件要动手的事。" in text, text[:400])
        check("the export has the lookup", "Lookup: archive search" in text, text[:400])
        check("the export does not name the internal tool",
              "kb_call" not in text, text[:400])
        check("the export hides absolute paths", "/Users/" not in text, text[:400])
        check("the export has the hit ids", "m11-00003" in text, text[:400])
        check("the export is plain text", "<html" not in text.lower())

        # A session that does not exist is not an error.
        empty = export_text("s-nothing")
        check("an unknown session exports cleanly",
              "no conversation yet" in empty, empty[:200])

        # Script content stays text.
        store.append_message(chat_id, "user", "<script>alert(1)</script>", round_index=3)
        store.append_message(chat_id, "assistant", "<b>bold</b>", round_index=3)
        view3 = turn_view(store.read_messages(chat_id))
        check("script markup is kept as text",
              view3[2]["question"] == "<script>alert(1)</script>",
              str(view3[2]["question"]))
        text3 = export_text("s-test")
        check("the export does not wrap the content in html",
              "<html" not in text3.lower() and "<body" not in text3.lower())

        # Two sessions cannot see each other.
        other = chat_id_for("s-other")
        store.append_message(other, "user", "别的会话", round_index=1)
        mine = turn_view(store.read_messages(chat_id))
        check("another session is invisible",
              all(entry["question"] != "别的会话" for entry in mine),
              str([entry["question"] for entry in mine]))

        check("evidence_from_records finds the hits",
              len(evidence_from_records(store.read_messages(chat_id))) == 2)
        check("evidence_from_records of nothing is empty",
              evidence_from_records([]) == [])
    finally:
        _store = old_store
        if old_env is None:
            os.environ.pop("AISC_WEB_SESSIONS_DIR", None)
        else:
            os.environ["AISC_WEB_SESSIONS_DIR"] = old_env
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
    print(export_text(""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
