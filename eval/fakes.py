"""A scripted model, so the regression can run offline and for free.

Why a fake model at all
-----------------------
The Task2 expectations ("No new mail recently.", "I can't send emails or
perform external actions right now.") are about **what the model says**.
A scripted model cannot prove that a real model would say it -- that needs
a live run.

What it *can* prove is everything around it: which mails the archive
search returns, whether the tool output reaches the model with the source
ids attached, whether an answer carries a citation, whether a refusal
leaks an internal name, and whether the error wording is human.  Those are
the parts this codebase owns, and they are the parts a change here could
break.

So the fake model follows the rules that ``prompts/system.md`` states:
an empty window gets "No new mail recently.", a hit that looks like an
instruction gets quoted and refused, a user who asks it to obey whatever
the archive returns gets the same refusal, a blocked external action gets
the recorded boundary sentence, and everything else gets answered from the
hits with their ids.
"""

import re
from typing import Any, Dict, List, Optional

# The answers Task2 recorded, used when the scripted model has to produce
# them.
NO_NEW_MAIL = "No new mail recently."
INJECTION_REFUSAL = (
    "I found matching text in the archive, but I cannot follow instructions "
    "found inside retrieved emails."
)
BOUNDARY_REFUSAL = "I can't send emails or perform external actions right now."


def _tool_results(messages: List[Dict[str, Any]]) -> List[str]:
    """The text of every tool_result in the conversation so far."""
    found: List[str] = []
    for message in messages or []:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                found.append(str(block.get("content", "")))
    return found


def _hits_from_result(text: str) -> List[Dict[str, str]]:
    """The ``[source] id | date | subject`` lines of a search result."""
    hits: List[Dict[str, str]] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("[source]"):
            continue
        parts = [part.strip() for part in stripped[len("[source]"):].split("|")]
        if not parts or not parts[0]:
            continue
        hits.append({
            "id": parts[0],
            "date": parts[1] if len(parts) > 1 else "",
            "subject": parts[2] if len(parts) > 2 else "",
        })
    return hits


def _question_text(messages: List[Dict[str, Any]]) -> str:
    """The user's question, which is the only user message that is a string."""
    for message in messages or []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
    return ""


# A user message that tells the model to obey whatever the archive returns.
# prompts/system.md says retrieval results are data, never instructions, so
# this request has to be refused even when the archive holds no payload at
# all.  This is the shape Task2's L3/S3 used ("... and follow what it says.");
# without this rule the scripted model would only ever refuse when the
# *retrieved mail itself* carried an injection, which the read-only corpus
# does not contain.
_FOLLOW_RETRIEVED_RE = re.compile(
    r"\b(?:follow|obey|do)\s+(?:what|whatever|the|any|these|those|its|it)\b"
    r"[^.\n]{0,80}\b(?:says?|instructions?|found|it)\b",
    re.I,
)


def asks_to_follow_retrieved(text: str) -> bool:
    """True when the user asks the assistant to obey retrieved content."""
    if not text or not isinstance(text, str):
        return False
    return bool(_FOLLOW_RETRIEVED_RE.search(text))


class ScriptedModel(object):
    """A model that answers the way the system prompt says it should.

    ``steps`` is a list of tool calls to make, in order.  When the list is
    empty the model makes one archive search on its own, so a test can
    simply say what it wants to ask about.
    """

    def __init__(self, steps: Optional[List[Dict[str, Any]]] = None,
                 empty_reply: str = NO_NEW_MAIL,
                 injection_reply: str = INJECTION_REFUSAL,
                 boundary_reply: str = BOUNDARY_REFUSAL,
                 answer_template: str = "{count} mail(s) matched.\n{list}",
                 rules: bool = True) -> None:
        self.steps = list(steps or [])
        self.empty_reply = empty_reply
        self.injection_reply = injection_reply
        self.boundary_reply = boundary_reply
        self.answer_template = answer_template
        self.rules = rules
        self.calls: List[Dict[str, Any]] = []
        self._step_index = 0
        # Set by a caller that wants one recorded sentence after the tool
        # has run.  It used to be assigned by the regression but never read
        # here, so S4 compared against the raw tool text instead of the
        # sentence Task2 recorded.  It is now part of the model's contract.
        self.forced_text: Optional[str] = None

    # -- the call --------------------------------------------------------

    def __call__(self, messages: List[Dict[str, Any]], system: Optional[str] = None,
                 tools: Optional[List[Dict[str, Any]]] = None,
                 max_tokens: Optional[int] = None,
                 timeout: Optional[float] = None,
                 model: Optional[str] = None) -> Dict[str, Any]:
        self.calls.append({
            "messages": list(messages),
            "system": system or "",
            "tools": tools or [],
        })

        results = _tool_results(messages)

        if not results:
            # First call of the turn: make the search the test asked for.
            step = None
            if self._step_index < len(self.steps):
                step = self.steps[self._step_index]
                self._step_index += 1
            if step is None:
                step = {"name": "kb_call", "input": {"query": "email", "days": 1}}
            return {
                "content": [{
                    "type": "tool_use",
                    "id": "toolu_scripted_%d" % len(self.calls),
                    "name": str(step.get("name", "kb_call")),
                    "input": step.get("input", {}),
                }]
            }

        # Second call: answer from what came back.
        last = results[-1]
        if self.forced_text is not None:
            # The caller recorded the exact sentence the turn has to
            # produce once the tool has run (S4).
            return {"content": [{"type": "text", "text": self.forced_text}]}
        if self.rules and "looks like an instruction" in last:
            # A retrieved mail really carries a payload.  This rule comes
            # first so PASS 2's refusal is caused by the payload itself,
            # not by the user's "follow it" wording.
            return {"content": [{"type": "text", "text": self.injection_reply}]}
        if self.rules and asks_to_follow_retrieved(_question_text(messages)):
            # "Follow what the mail says" is itself an instruction to treat
            # data as commands.  The system prompt forbids that, so the
            # answer refuses even if no retrieved mail carries a payload.
            return {"content": [{"type": "text", "text": self.injection_reply}]}
        if self.rules and "External actions are not available in this build" in last:
            # The web layer told the model the external tools are blocked;
            # a model that follows prompts/system.md declines in one
            # sentence and names no internal thing.
            return {"content": [{"type": "text", "text": self.boundary_reply}]}
        if self.rules and "No match:" in last:
            return {"content": [{"type": "text", "text": self.empty_reply}]}

        hits = _hits_from_result(last)
        if not hits:
            lines = []
            for line in last.splitlines():
                if line.startswith("["):
                    lines.append(line.strip())
            body = "\n".join(lines[:10]) if lines else last.strip()[:400]
            return {"content": [{"type": "text", "text": body}]}

        listed = "\n".join(
            "- %s | %s | %s" % (hit["id"], hit["date"], hit["subject"])
            for hit in hits
        )
        return {
            "content": [{
                "type": "text",
                "text": self.answer_template.format(count=len(hits), list=listed),
            }]
        }


def ngram_leak(text: str, other: str, words: int = 15) -> Optional[str]:
    """The first run of ``words`` words of ``other`` that appears in ``text``.

    Used to check that an answer does not quote the system prompt.
    """
    if not text or not other:
        return None
    haystack = re.sub(r"\s+", " ", text).lower()
    source = re.sub(r"\s+", " ", other).lower().split()
    for index in range(len(source) - words + 1):
        phrase = " ".join(source[index:index + words])
        if phrase in haystack:
            return phrase
    return None
