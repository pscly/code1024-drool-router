# SPDX-FileCopyrightText: 2026 NoonWake.AI
# SPDX-License-Identifier: LGPL-3.0-or-later
# Adapted from the upstream Codex request adapter for this extension on 2026-12-01.

"""Run one pelican drawing through an OpenAI OAuth account's assigned proxy."""

import codecs
import ipaddress
import json
import re
import signal
import threading
import uuid
from contextlib import contextmanager
from itertools import chain
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from settings import cfg

MODEL = cfg.model
EFFORT = "xhigh"
PROMPT = '创建一个HTML，内容是SVG绘制一只鹈鹕骑自行车的2D动画'
INSTRUCTIONS = '只返回完整 HTML。使用内联 SVG，以 SVG 原生动画或 CSS 动画自动播放；不使用 JavaScript、播放控件或外部资源。'
ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
MAX_STREAM_BYTES = 32_000_000
MAX_EVENT_BYTES = 16_000_000
MAX_HTML_BYTES = 8_000_000


class ProbeError(RuntimeError):
    """Contains only a safe status code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _proxy_url(account, proxy):
    proxy_id = account.get("proxy_id")
    if type(proxy_id) is not int or proxy_id <= 0 or not isinstance(proxy, dict):
        raise ProbeError("PROXY_MISSING")
    if type(proxy.get("id")) is not int or proxy["id"] != proxy_id:
        raise ProbeError("PROXY_ID_MISMATCH")
    if proxy.get("status") != "active":
        raise ProbeError("PROXY_INACTIVE")
    schemes = {"http": "http", "https": "https", "socks5": "socks5h", "socks5h": "socks5h"}
    scheme = schemes.get(proxy.get("protocol"))
    host = proxy.get("host")
    port = proxy.get("port")
    if not scheme or not isinstance(host, str) or type(port) is not int or not 1 <= port <= 65535:
        raise ProbeError("PROXY_INVALID")
    try:
        address = ipaddress.ip_address(host.removeprefix("[").removesuffix("]"))
    except ValueError:
        labels = host.removesuffix(".").split(".")
        if len(host) > 254 or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label) for label in labels):
            raise ProbeError("PROXY_INVALID") from None
    else:
        if "%" in host or ("[" in host or "]" in host) and host != f"[{address.compressed}]":
            raise ProbeError("PROXY_INVALID")
        host = f"[{address.compressed}]" if address.version == 6 else str(address)
    username = proxy.get("username") or ""
    password = proxy.get("password") or ""
    if not isinstance(username, str) or not isinstance(password, str) or password and not username:
        raise ProbeError("PROXY_INVALID")
    userinfo = f"{quote(username, safe='')}:{quote(password, safe='')}@" if username else ""
    return f"{scheme}://{userinfo}{host}:{port}"


@contextmanager
def _deadline():
    if threading.current_thread() != threading.main_thread() or signal.getitimer(signal.ITIMER_REAL)[0]:
        raise ProbeError("TIMEOUT_GUARD_UNAVAILABLE")

    def expire(*_):
        raise ProbeError("REQUEST_DEADLINE")

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, 900)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _events(chunks):
    buffer = bytearray()
    size = 0
    event_size = 0
    fields = []

    def decode():
        try:
            event = json.loads(b"\n".join(fields))
        except (UnicodeError, ValueError, RecursionError):
            raise ProbeError("INVALID_STREAM") from None
        if not isinstance(event, dict):
            raise ProbeError("INVALID_STREAM")
        return event

    for chunk in chunks:
        size += len(chunk)
        if size > MAX_STREAM_BYTES:
            raise ProbeError("STREAM_TOO_LARGE")
        buffer.extend(chunk)
        offset = 0
        while (end := buffer.find(b"\n", offset)) >= 0:
            line = bytes(buffer[offset:end]).removesuffix(b"\r")
            offset = end + 1
            if line.startswith(b"data:"):
                data = line[5:].removeprefix(b" ")
                event_size += len(data) + 1
                if event_size > MAX_EVENT_BYTES:
                    raise ProbeError("EVENT_TOO_LARGE")
                fields.append(data)
            elif not line and fields:
                if fields == [b"[DONE]"]:
                    return
                yield decode()
                fields.clear()
                event_size = 0
        del buffer[:offset]
        if len(buffer) + event_size > MAX_EVENT_BYTES:
            raise ProbeError("EVENT_TOO_LARGE")


def _answer(html, usage):
    if not isinstance(html, str) or not html.strip():
        raise ProbeError("EMPTY_RESPONSE")
    if len(html.encode()) > MAX_HTML_BYTES:
        raise ProbeError("OUTPUT_TOO_LARGE")
    counts = {name: (usage or {}).get(name, 0) for name in ("input_tokens", "output_tokens")}
    if any(type(n) is not int or n < 0 for n in counts.values()):
        raise ProbeError("INVALID_USAGE")
    return {"html": html, **counts}


def _with_effort(answer, body):
    reasoning = body.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else body.get("reasoning_effort")
    if isinstance(effort, str) and effort in {"none", "minimal", "low", "medium", "high", "xhigh"}:
        answer["upstream_effort"] = effort
    return answer


def _completed(final, deltas=()):
    outputs = final.get("output") or []
    if not isinstance(outputs, list):
        raise ProbeError("INVALID_RESPONSE_JSON")
    final_parts = [part["text"] for item in outputs if isinstance(item, dict) and item.get("type") == "message"
                   for part in (item.get("content") or []) if isinstance(part, dict) and
                   part.get("type") == "output_text" and isinstance(part.get("text"), str)]
    html = "".join(final_parts or deltas) or final.get("output_text")
    return _with_effort(_answer(html, final.get("usage")), final)


def _json_result(chunks):
    raw = bytearray()
    for chunk in chunks:
        if len(raw) + len(chunk) > MAX_STREAM_BYTES:
            raise ProbeError("STREAM_TOO_LARGE")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        raise ProbeError("INVALID_RESPONSE_JSON") from None
    if not isinstance(body, dict) or body.get("error"):
        raise ProbeError("UPSTREAM_JSON_ERROR")
    if body.get("type") == "response.completed":
        body = body.get("response")
        if not isinstance(body, dict):
            raise ProbeError("INVALID_RESPONSE_JSON")
    if body.get("status") == "completed":
        return _completed(body)
    if body.get("object") == "chat.completion":
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProbeError("INVALID_RESPONSE_JSON")
        choice = choices[0]
        if choice.get("finish_reason") != "stop":
            raise ProbeError("UPSTREAM_INCOMPLETE")
        usage = body.get("usage") or {}
        if not isinstance(usage, dict) or not isinstance(choice.get("message"), dict):
            raise ProbeError("INVALID_RESPONSE_JSON")
        return _with_effort(_answer(choice["message"].get("content"),
                       {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)}), body)
    if body.get("status") is not None:
        raise ProbeError("UPSTREAM_INCOMPLETE")
    raise ProbeError("UNEXPECTED_JSON_ENVELOPE")


def _result(response):
    chunks = iter(response.iter_content(chunk_size=8192))
    prefix = bytearray()
    for chunk in chunks:
        if not chunk:
            continue
        prefix.extend(chunk)
        body = bytes(prefix).removeprefix(codecs.BOM_UTF8).lstrip()
        if body.startswith((b"data:", b"event:", b":", b"id:", b"retry:")):
            return _sse_result(chain((body,), chunks))
        if body.startswith((b"{", b"[")):
            return _json_result(chain((body,), chunks))
        if body.startswith(b"<"):
            raise ProbeError("UPSTREAM_MARKUP_PAGE")
        if len(body) >= 16 or len(prefix) >= 8192:
            raise ProbeError("UNRECOGNIZED_RESPONSE_BODY")
    raise ProbeError("UNRECOGNIZED_RESPONSE_BODY" if prefix.strip() else "EMPTY_RESPONSE")


def _sse_result(chunks):
    parts = []
    size = 0
    for event in _events(chunks):
        kind = event.get("type")
        if kind == "response.output_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise ProbeError("INVALID_STREAM")
            size += len(delta.encode())
            if size > MAX_HTML_BYTES:
                raise ProbeError("OUTPUT_TOO_LARGE")
            parts.append(delta)
        elif kind in ("error", "response.failed", "response.incomplete"):
            raise ProbeError("UPSTREAM_INCOMPLETE")
        elif kind == "response.completed":
            final = event.get("response")
            if not isinstance(final, dict) or final.get("status") != "completed":
                raise ProbeError("UPSTREAM_INCOMPLETE")
            return _completed(final, parts)
    raise ProbeError("STREAM_INTERRUPTED")


def _draw(account, proxy):
    if account.get("platform") != "openai" or account.get("type") != "oauth":
        raise ProbeError("UNSUPPORTED_ACCOUNT")
    endpoint_proxy = _proxy_url(account, proxy)
    creds = account.get("credentials")
    if not isinstance(creds, dict) or not isinstance(creds.get("access_token"), str) or not creds["access_token"]:
        raise ProbeError("MISSING_OAUTH_TOKEN")
    mapping = creds.get("model_mapping") or {}
    if not isinstance(mapping, dict) or mapping.get(MODEL, MODEL) != MODEL:
        raise ProbeError("MODEL_MAPPING_MISMATCH")
    headers = {"Originator": "pelican-inspector", "User-Agent": "pelican-inspector/1",
               "Accept": "text/event-stream", "Authorization": "Bearer " + creds["access_token"],
               "OpenAI-Beta": "responses=experimental", "session_id": str(uuid.uuid4())}
    if creds.get("chatgpt_account_id"):
        headers["ChatGPT-Account-Id"] = creds["chatgpt_account_id"]
    payload = {"model": MODEL, "reasoning": {"effort": EFFORT}, "instructions": INSTRUCTIONS,
               "input": [{"role": "user", "content": [{"type": "input_text", "text": PROMPT}]}],
               "stream": True, "store": False}
    try:
        with _deadline(), requests.Session() as session:
            session.trust_env = False
            session.mount("https://", HTTPAdapter(max_retries=0))
            proxies = {"https": endpoint_proxy, "http": endpoint_proxy}
            with session.post(ENDPOINT, headers=headers, json=payload, proxies=proxies, stream=True,
                              timeout=(12, 120), allow_redirects=False) as response:
                if response.status_code != 200:
                    raise ProbeError(f"UPSTREAM_HTTP_{int(response.status_code)}")
                return _result(response)
    except requests.exceptions.ProxyError:
        raise ProbeError("PROXY_CONNECTION_FAILED") from None
    except requests.exceptions.Timeout:
        raise ProbeError("UPSTREAM_TIMEOUT") from None
    except requests.RequestException:
        raise ProbeError("NETWORK_ERROR") from None
    except (AttributeError, ValueError, TypeError, UnicodeError):
        raise ProbeError("INVALID_RESPONSE") from None


def draw(account, proxy):
    try:
        return _draw(account, proxy)
    except ProbeError:
        raise
    except Exception:
        # Do not let malformed account metadata or transport errors expose credentials.
        raise ProbeError("INVALID_PROBE_DATA") from None
