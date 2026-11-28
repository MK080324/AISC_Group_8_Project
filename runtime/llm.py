"""Minimal Anthropic Messages API client built on urllib.

Deliberately not the SDK: the target host installs no third-party packages.
Every failure mode (connection refused, timeout, non-2xx, non-JSON body) is
funnelled into :class:`LLMError` subclasses so callers never have to catch
``URLError``/``HTTPError`` and the API key can never leak into a message.
"""

import json
import os
import socket
import ssl
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from runtime import config

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 4096


def _ssl_context() -> Optional[ssl.SSLContext]:
    """An SSL context that can actually verify the relay's certificate.

    Python's default context points at Homebrew's
    ``/usr/local/etc/openssl@3/cert.pem`` on this machine, and that file
    does not exist -- so every HTTPS call fails with "self-signed
    certificate in certificate chain" even though the network is fine.

    Fall back, in order: certifi (ships with Homebrew Python), the
    system's ``/etc/ssl/cert.pem``, then the default context.
    """
    try:
        import certifi  # type: ignore

        context = ssl.create_default_context(cafile=certifi.where())
        if context.get_ca_certs():
            return context
    except Exception:
        pass

    for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if os.path.isfile(candidate):
            try:
                context = ssl.create_default_context(cafile=candidate)
                if context.get_ca_certs():
                    return context
            except Exception:
                continue

    return None


_SSL_CONTEXT: Optional[ssl.SSLContext] = None
_SSL_CONTEXT_READY = False


def _get_ssl_context() -> Optional[ssl.SSLContext]:
    """The shared SSL context, built once."""
    global _SSL_CONTEXT, _SSL_CONTEXT_READY
    if not _SSL_CONTEXT_READY:
        try:
            _SSL_CONTEXT = _ssl_context()
        except Exception:
            _SSL_CONTEXT = None
        _SSL_CONTEXT_READY = True
    return _SSL_CONTEXT


class LLMError(Exception):
    """Base class for every failure raised by this module."""


class LLMConnectionError(LLMError):
    """The endpoint could not be reached at all."""


class LLMTimeoutError(LLMError):
    """The endpoint did not answer within the timeout."""


class LLMHTTPError(LLMError):
    """The endpoint answered with a non-2xx status."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__("HTTP %s: %s" % (status, body[:500]))
        self.status = status
        self.body = body


class LLMParseError(LLMError):
    """The endpoint answered 2xx but the body was not the JSON we expected."""


def _base_url() -> str:
    """The relay this runtime talks to.

    ``AISC_LLM_BASE_URL`` is the runtime's own setting and deliberately
    separate from ``ANTHROPIC_BASE_URL``: that one belongs to the
    machine's Claude Code setup and points at a local shim whose model
    list has nothing to do with this project.
    """
    return str(config.get("AISC_LLM_BASE_URL", "ai.gagamin.com"))


def _api_key() -> Optional[str]:
    """The relay key.

    Order: the environment variable ``AISC_LLM_API_KEY``, then the config
    file next to the code, then the environment variable named by
    ``AISC_LLM_API_KEY_ENV`` (GAGAMIN_RELAY_KEY).
    """
    env_value = os.environ.get("AISC_LLM_API_KEY")
    if env_value and env_value.strip():
        return env_value.strip()

    from_file = config.get_from_file("AISC_LLM_API_KEY")
    if from_file and str(from_file).strip():
        return str(from_file).strip()

    env_name = str(config.get("AISC_LLM_API_KEY_ENV", "GAGAMIN_RELAY_KEY"))
    value = os.environ.get(env_name)
    if value and value.strip():
        return value.strip()
    return None


def _endpoint() -> str:
    """Build ``{base}/v1/messages`` without duplicating an existing ``/v1``.

    The base URL may be given as a bare host (``ai.gagamin.com``) with no
    scheme -- that is how it is configured. urllib needs a scheme, so
    default to https when one is missing.
    """
    base = _base_url().strip().rstrip("/")
    if "://" not in base:
        base = "https://" + base
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def _headers() -> Dict[str, str]:
    """Build request headers.  Never logged, never printed."""
    api_key = _api_key()
    headers = {
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    if api_key:
        headers["x-api-key"] = api_key
    return headers


def model_name() -> str:
    """The model id this runtime talks to."""
    return str(config.get("AISC_MODEL", "claude-opus-5"))


def _post(payload: Dict[str, Any], timeout: float) -> bytes:
    """POST JSON to the Messages endpoint and return the raw body bytes."""
    url = _endpoint()
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=_headers(), method="POST")
    context = _get_ssl_context()
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            pass
        detail = raw.decode("utf-8", "replace")
        raise LLMHTTPError(exc.code, detail)
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, socket.timeout):
            raise LLMTimeoutError("request timed out after %ss" % timeout)
        raise LLMConnectionError("could not reach %s: %s" % (url, reason))
    except socket.timeout:
        raise LLMTimeoutError("request timed out after %ss" % timeout)


def call_model(
    messages: List[Dict[str, Any]],
    system: Optional[str] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout: float = 60.0,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """One non-streaming call to the Messages API.

    Returns the decoded JSON response.  Raises :class:`LLMError` subclasses
    for every failure mode.
    """
    payload: Dict[str, Any] = {
        "model": model or model_name(),
        "max_tokens": int(max_tokens),
        "messages": messages,
    }
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = tools

    raw = _post(payload, timeout)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise LLMParseError("response body was not valid JSON: %s" % exc)
    if not isinstance(parsed, dict):
        raise LLMParseError("response body was not a JSON object")
    return parsed


def call_model_stream(
    messages: List[Dict[str, Any]],
    system: Optional[str] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout: float = 60.0,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """One streaming call; the SSE events are folded into a normal response.

    Streaming is optional -- :func:`call_model` is what the agent loop uses by
    default.  This exists so a future caller can watch tokens arrive.
    """
    payload: Dict[str, Any] = {
        "model": model or model_name(),
        "max_tokens": int(max_tokens),
        "messages": messages,
        "stream": True,
    }
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = tools

    url = _endpoint()
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=_headers(), method="POST")
    context = _get_ssl_context()
    try:
        response = urllib.request.urlopen(request, timeout=timeout, context=context)
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            pass
        raise LLMHTTPError(exc.code, raw.decode("utf-8", "replace"))
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, socket.timeout):
            raise LLMTimeoutError("request timed out after %ss" % timeout)
        raise LLMConnectionError("could not reach %s: %s" % (url, reason))
    except socket.timeout:
        raise LLMTimeoutError("request timed out after %ss" % timeout)

    return _fold_sse(response)


def _fold_sse(response: Any) -> Dict[str, Any]:
    """Turn an Anthropic SSE stream into the same shape a normal call returns."""
    blocks: List[Dict[str, Any]] = []
    partial_json: Dict[int, str] = {}
    final: Dict[str, Any] = {}

    try:
        for raw_line in response:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            if event_type == "content_block_start":
                block = event.get("content_block") or {}
                index = int(event.get("index", len(blocks)))
                while len(blocks) <= index:
                    blocks.append({"type": "text", "text": ""})
                blocks[index] = dict(block)
                if block.get("type") == "tool_use":
                    partial_json[index] = ""
            elif event_type == "content_block_delta":
                delta = event.get("delta") or {}
                index = int(event.get("index", 0))
                while len(blocks) <= index:
                    blocks.append({"type": "text", "text": ""})
                if delta.get("type") == "text_delta":
                    blocks[index].setdefault("type", "text")
                    blocks[index]["text"] = blocks[index].get("text", "") + delta.get("text", "")
                elif delta.get("type") == "input_json_delta":
                    partial_json[index] = partial_json.get(index, "") + delta.get("partial_json", "")
            elif event_type == "message_delta":
                delta = event.get("delta") or {}
                if delta.get("stop_reason"):
                    final["stop_reason"] = delta["stop_reason"]
    finally:
        try:
            response.close()
        except Exception:
            pass

    for index, chunk in partial_json.items():
        if index < len(blocks) and chunk:
            try:
                blocks[index]["input"] = json.loads(chunk)
            except ValueError:
                blocks[index]["input"] = {}

    final.setdefault("role", "assistant")
    final["content"] = blocks
    return final
