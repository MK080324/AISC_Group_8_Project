"""The agent main loop.

Shape of one turn::

    messages = [system, history..., user]
    loop:
        resp = call_model(messages, tools=...)
        no tool_use  -> return the last assistant text, done
        run every tool_use -> pack the results into one user message -> continue

Hard limits (contract): at most 8 tool calls per turn, 120 s per turn.  When a
limit is hit the loop returns a short explanation instead of spinning.

A failing tool must never kill the turn: its error is fed back to the model
as a tool_result so the model can decide what to do next.
"""

import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from runtime import config, current_chat, llm, registry
from runtime.session import SessionStore


def _set_current_chat(chat_id: Any) -> None:
    """Tell the tg_call tool which chat this turn belongs to."""
    try:
        current_chat.set_current_chat(chat_id)
    except Exception:  # noqa: BLE001 -- a missing hint is not fatal
        pass


def _clear_current_chat() -> None:
    """Forget the current chat when the turn is over."""
    try:
        current_chat.clear_current_chat()
    except Exception:  # noqa: BLE001
        pass

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYSTEM_PROMPT_PATH = os.path.join(PROJECT_ROOT, "prompts", "system.md")

MAX_TOOL_CALLS = 8
TURN_TIMEOUT_SECONDS = 120.0


def default_max_tool_calls() -> int:
    """The per-turn tool call cap (contract: 8, configurable)."""
    return max(1, config.get_int("AISC_MAX_TOOL_CALLS", MAX_TOOL_CALLS))


def default_turn_timeout() -> float:
    """The per-turn time budget in seconds (contract: 120, configurable)."""
    value = config.get_float("AISC_LOOP_TIMEOUT", TURN_TIMEOUT_SECONDS)
    return value if value > 0 else TURN_TIMEOUT_SECONDS

EMPTY_ANSWER_TEXT = "(The model did not return any text this time.)"
TOOL_LIMIT_TEXT = "(Hit the tool-call limit for this turn -- here is what I have so far.)"
TURN_TIMEOUT_TEXT = "(This turn timed out -- here is what I found so far.)"

_system_prompt_cache: Optional[str] = None


def load_system_prompt(path: Optional[str] = None) -> str:
    """Read the system prompt verbatim.

    The file is used as-is: no rewriting, no interpolation.  Front matter (if
    present) is part of the file and is kept, because the contract says the
    whole markdown goes into the system role unmodified.
    """
    global _system_prompt_cache
    if path is not None:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    if _system_prompt_cache is not None:
        return _system_prompt_cache
    try:
        with open(SYSTEM_PROMPT_PATH, "r", encoding="utf-8") as handle:
            _system_prompt_cache = handle.read()
    except OSError:
        _system_prompt_cache = ""
    return _system_prompt_cache


def _text_from_blocks(content: Any) -> str:
    """Join the text blocks of an assistant message."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    parts: List[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "".join(parts)


def _tool_uses_from(content: Any) -> List[Dict[str, Any]]:
    """Pick the tool_use blocks out of an assistant message."""
    if not isinstance(content, list):
        return []
    return [
        block
        for block in content
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]


class AgentLoop(object):
    """Runs one turn (or many) of the agent against the model."""

    def __init__(
        self,
        store: Optional[SessionStore] = None,
        model_call: Optional[Callable[..., Dict[str, Any]]] = None,
        tool_dispatch: Optional[Callable[..., str]] = None,
        system_prompt: Optional[str] = None,
        max_tool_calls: Optional[int] = None,
        turn_timeout: Optional[float] = None,
        max_tokens: int = 4096,
        tool_timeout: Optional[float] = None,
        on_tool_start: Optional[Callable[[Any, str], None]] = None,
        on_tool_end: Optional[Callable[[Any, str], None]] = None,
        on_turn_end: Optional[Callable[[Any], None]] = None,
    ) -> None:
        self.store = store or SessionStore()
        # Injectable so the self test can run without network or money.
        self.model_call = model_call or llm.call_model
        self.tool_dispatch = tool_dispatch or registry.dispatch
        self.system_prompt = system_prompt
        # Called around a tool run. The server uses these to put a
        # transient "searching..." notice up while a search is in flight
        # and take it down again once the answer is on its way.
        self.on_tool_start = on_tool_start
        self.on_tool_end = on_tool_end
        self.on_turn_end = on_turn_end
        self.max_tool_calls = (
            max_tool_calls if max_tool_calls is not None else default_max_tool_calls()
        )
        self.turn_timeout = (
            turn_timeout if turn_timeout is not None else default_turn_timeout()
        )
        self.max_tokens = max_tokens
        self.tool_timeout = (
            tool_timeout
            if tool_timeout is not None
            else max(1.0, config.get_float("AISC_TOOL_TIMEOUT", 60.0))
        )

    # ------------------------------------------------------------------ api

    def run_turn(
        self,
        chat_id: Any,
        user_text: str,
        identity: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> str:
        """Handle one user message and return the reply text.

        The chat lock and a global concurrency slot are held for the whole
        turn, so two messages for the same chat queue up while different chats
        run in parallel.
        """
        deadline = time.monotonic() + (self.turn_timeout if timeout is None else timeout)

        with self.store.turn_context(chat_id):
            # Tell the tg_call tool which chat this turn belongs to, so the
            # model does not have to pass chat_id itself.
            _set_current_chat(chat_id)
            try:
                return self._run_turn_locked(chat_id, user_text, identity, deadline)
            finally:
                # Whatever way the turn ended -- answered, timed out, tool
                # budget spent -- the turn is over. The server uses this to
                # take the transient "Searching Your Inbox..." notice down.
                self._end_turn(chat_id)
                _clear_current_chat()

    def _run_turn_locked(
        self,
        chat_id: Any,
        user_text: str,
        identity: Optional[str],
        deadline: float,
    ) -> str:
        """The body of a turn. The chat lock is already held."""
        history = self.store.history_for_model(chat_id)
        messages: List[Dict[str, Any]] = list(history)
        messages.append({"role": "user", "content": user_text})

        system = self.system_prompt if self.system_prompt is not None else load_system_prompt()
        tools = registry.get_tool_schemas()

        round_index = self._next_round_index(chat_id)
        self.store.append_message(
            chat_id, "user", user_text, round_index=round_index
        )

        reply, tool_calls = self._run_loop(
            messages, system, tools, deadline, chat_id, round_index
        )

        self.store.append_message(
            chat_id, "assistant", reply, round_index=round_index
        )
        if identity:
            meta = self.store.read_meta(chat_id)
            meta["identity"] = identity
            self.store.write_meta(chat_id, meta)
        return reply

    # -------------------------------------------------------------- internals

    def _next_round_index(self, chat_id: Any) -> int:
        meta = self.store.read_meta(chat_id)
        current = meta.get("round")
        if isinstance(current, int):
            return current + 1
        return 1

    def _run_loop(
        self,
        messages: List[Dict[str, Any]],
        system: str,
        tools: List[Dict[str, Any]],
        deadline: float,
        chat_id: Any,
        round_index: int,
    ) -> Tuple[str, int]:
        """The tool-calling loop.  Returns ``(reply_text, tool_call_count)``."""
        tool_calls = 0
        tools_announced = False

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return TURN_TIMEOUT_TEXT, tool_calls

            # A single model call may not eat the whole turn budget.
            request_timeout = min(remaining, self.tool_timeout)

            try:
                response = self.model_call(
                    messages,
                    system=system,
                    tools=tools,
                    max_tokens=self.max_tokens,
                    timeout=request_timeout,
                )
            except llm.LLMTimeoutError:
                return TURN_TIMEOUT_TEXT, tool_calls
            except llm.LLMError as exc:
                # A timeout that surfaced as a generic error still means the
                # turn ran out of time.
                if time.monotonic() >= deadline:
                    return TURN_TIMEOUT_TEXT, tool_calls
                return ("(Model call failed: %s)" % exc), tool_calls
            except Exception as exc:  # noqa: BLE001 -- never crash the caller
                return ("(Model call error: %s)" % type(exc).__name__), tool_calls

            # The call may have overrun the budget even though it returned.
            if time.monotonic() >= deadline:
                return TURN_TIMEOUT_TEXT, tool_calls

            content = response.get("content") if isinstance(response, dict) else None
            tool_uses = _tool_uses_from(content)

            if not tool_uses:
                text = _text_from_blocks(content).strip()
                if not text:
                    text = EMPTY_ANSWER_TEXT
                return text, tool_calls

            # The assistant message carrying the tool_use blocks has to go
            # into the transcript before the matching tool_result message.
            messages.append({"role": "assistant", "content": content})


            # Only as many tool calls as the budget allows.  The rest are
            # answered with an error tool_result so the model sees a complete,
            # well-formed turn and can decide what to do.
            # Tell the user a lookup is starting (the server puts a
            # short notice up for the searches). One notice per turn: it
            # stays up while the lookups run and comes down once the
            # model has its answer.
            if not tools_announced:
                # Ask the callback about every tool in the round: it knows
                # which ones are worth a notice, and it answers whether one
                # is actually up now.
                for tool_use in tool_uses:
                    name = str(tool_use.get("name", ""))
                    if name and self._announce_tools(chat_id, name):
                        tools_announced = True
                        break

            budget = self.max_tool_calls - tool_calls
            executed = self._append_tool_results(
                messages, tool_uses, chat_id, round_index, budget_left=budget
            )
            tool_calls += executed

            if tool_calls >= self.max_tool_calls:
                # The tool budget is spent.  Give the model one last chance to
                # put what it found together, but without tools so it cannot
                # start another round.
                return self._final_summary(messages, system, deadline), tool_calls

    def _final_summary(
        self,
        messages: List[Dict[str, Any]],
        system: str,
        deadline: float,
    ) -> str:
        """Ask the model for a closing summary, without tools.

        Used when the tool budget ran out: a summary is more useful to the
        user than a bare apology.  If the call fails we fall back to the
        canned explanation.
        """
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return TOOL_LIMIT_TEXT
        try:
            response = self.model_call(
                messages,
                system=system,
                tools=None,
                max_tokens=self.max_tokens,
                timeout=min(remaining, self.tool_timeout),
            )
        except llm.LLMError:
            return TOOL_LIMIT_TEXT
        except Exception:
            return TOOL_LIMIT_TEXT

        content = response.get("content") if isinstance(response, dict) else None
        # A tool_use here would mean the model ignored the no-tools request;
        # do not pass that on to the user as an answer.
        if _tool_uses_from(content):
            return TOOL_LIMIT_TEXT
        text = _text_from_blocks(content).strip()
        return text if text else TOOL_LIMIT_TEXT

    def _announce_tools(self, chat_id: Any, tool_name: str) -> bool:
        """Tell the user the agent is about to look something up.

        Returns True when a notice is now up, so the loop knows it has to
        take it down again at the end of the turn. A failure here must
        never break the turn: the user simply does not see the notice.
        """
        if self.on_tool_start is None:
            return False
        try:
            return bool(self.on_tool_start(chat_id, tool_name))
        except Exception:  # noqa: BLE001 -- a notice is best-effort
            return False

    def _end_turn(self, chat_id: Any) -> None:
        """The turn is over, however it ended."""
        if self.on_turn_end is None:
            return
        try:
            self.on_turn_end(chat_id)
        except Exception:  # noqa: BLE001 -- best-effort
            pass

    def _finish_tools(self, chat_id: Any, tool_name: str) -> None:
        """Tell the user the lookup is over (the notice is taken down)."""
        if self.on_tool_end is None:
            return
        try:
            self.on_tool_end(chat_id, tool_name)
        except Exception:  # noqa: BLE001 -- best-effort
            pass

    def _append_tool_results(
        self,
        messages: List[Dict[str, Any]],
        tool_uses: List[Dict[str, Any]],
        chat_id: Any,
        round_index: int,
        budget_left: int,
    ) -> int:
        """Run every tool_use and pack the results into one user message.

        Returns how many tools were actually executed (the ones past the
        budget get an error tool_result instead of running).
        """
        results: List[Dict[str, Any]] = []
        executed = 0
        tool_use_blocks: List[Dict[str, Any]] = []

        for index, tool_use in enumerate(tool_uses):
            tool_use_id = str(tool_use.get("id", "tool_%d" % index))
            tool_name = str(tool_use.get("name", "unknown"))
            arguments = tool_use.get("input")
            if not isinstance(arguments, dict):
                arguments = {}

            tool_use_blocks.append(
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": tool_name,
                    "input": arguments,
                }
            )

            if budget_left <= 0:
                text = "Error: the tool-call limit for this turn was reached, "
                text += "%s was not run." % tool_name
                is_error = True
            else:
                budget_left -= 1
                executed += 1

                try:
                    text = self.tool_dispatch(tool_name, arguments)
                    is_error = False
                    if not isinstance(text, str):
                        text = str(text)
                    if not text.strip():
                        text = "工具 %s 没有返回内容。" % tool_name
                except Exception as exc:  # noqa: BLE001 -- a broken tool is data
                    text = "错误：工具 %s 执行失败：%s: %s" % (
                        tool_name,
                        type(exc).__name__,
                        exc,
                    )
                    is_error = True


            # Report the tool by its real name: the server needs to know
            # whether the model sent its own reply (tg_call) so it does not
            # send a second copy of it.
            self._finish_tools(chat_id, tool_name)

            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": text,
                    "is_error": is_error,
                }
            )

        messages.append({"role": "user", "content": results})

        # Persist the tool activity so the next turn's history contains it
        # -- in exactly the shape the API wants it back, so the stored
        # records can go straight into the messages array.
        if tool_use_blocks:
            self.store.append_message(
                chat_id, "assistant", tool_use_blocks, round_index=round_index
            )
            self.store.append_message(
                chat_id, "user", results, round_index=round_index
            )

        return executed


def run_turn(chat_id: Any, user_text: str, **kwargs: Any) -> str:
    """Convenience wrapper: one turn with the default agent."""
    return AgentLoop(**kwargs).run_turn(chat_id, user_text)
