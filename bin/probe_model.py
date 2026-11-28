#!/usr/bin/env python3
"""Probe the local model gateway: list models, then try one real call.

Read-only apart from the final model call. Uses the same credential
resolution as the runtime so what it prints is what the runtime will do.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import config  # noqa: E402
from runtime.llm import _get_ssl_context  # noqa: E402


def _headers():
    key = config.get("AISC_LLM_API_KEY")
    if not key:
        env_name = str(config.get("AISC_LLM_API_KEY_ENV", "GAGAMIN_RELAY_KEY"))
        key = os.environ.get(env_name)
    headers = {"anthropic-version": "2023-06-01", "content-type": "application/json"}
    if key:
        headers["x-api-key"] = str(key)
    return headers


def _get(path):
    import urllib.request
    import urllib.error

    base = str(config.get("AISC_LLM_BASE_URL", "ai.gagamin.com")).strip().rstrip("/")
    if "://" not in base:
        base = "https://" + base
    url = base + path
    req = urllib.request.Request(url, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=15, context=_get_ssl_context()) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return None, "%s: %s" % (type(exc).__name__, exc)


def _post(path, payload):
    import urllib.request
    import urllib.error

    base = str(config.get("AISC_LLM_BASE_URL", "ai.gagamin.com")).strip().rstrip("/")
    if "://" not in base:
        base = "https://" + base
    url = base + path
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=_headers(), method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=60, context=_get_ssl_context()) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return None, "%s: %s" % (type(exc).__name__, exc)


def main():
    print("=== 配置 ===")
    print("base_url :", config.get("AISC_LLM_BASE_URL"))
    print("model    :", config.get("AISC_MODEL"))

    print("\n=== GET /v1/models ===")
    status, body = _get("/v1/models")
    print("HTTP", status)
    try:
        data = json.loads(body)
        models = data.get("data") or data.get("models") or []
        if isinstance(models, list):
            for m in models:
                if isinstance(m, dict):
                    print("  -", m.get("id") or m.get("name"))
                else:
                    print("  -", m)
        else:
            print("  (结构不是列表)", str(data)[:300])
    except ValueError:
        print("  非 JSON:", body[:300])

    print("\n=== POST /v1/messages (真实调用) ===")
    payload = {
        "model": str(config.get("AISC_MODEL")),
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "用一句话说你好。"}],
    }
    status, body = _post("/v1/messages", payload)
    print("HTTP", status)
    try:
        data = json.loads(body)
        if data.get("error"):
            print("  error:", data["error"])
        content = data.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    print("  reply:", block.get("text", "")[:200])
        else:
            print("  raw:", str(data)[:400])
    except ValueError:
        print("  非 JSON:", body[:400])


if __name__ == "__main__":
    main()
