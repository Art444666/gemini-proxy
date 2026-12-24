"""Anthropic Messages API compatibility layer for the gemini-proxy gateway.

Adds `/v1/messages` (JSON + SSE streaming) and `/v1/messages/count_tokens`
on top of the existing OpenAI-compatible gateway, so Anthropic clients
(Claude Code, anthropic SDKs) can drive the Gemini / Groq / TokenHarbor
upstreams behind this proxy.

Environment:
    ANTHROPIC_DEFAULT_MODEL   model used when the client asks for a claude-* id
                              (default: GEMINI_DEFAULT_MODEL or gemini-3.5-flash)
    ANTHROPIC_MODEL_MAP       optional JSON map, e.g.
                              {"claude-sonnet-4-5": "gemini-2.5-pro"}
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.requests import Request as ASGIRequest

FALLBACK_MODEL = "gemini-3.5-flash"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _new_message_id() -> str:
    return "msg_" + uuid.uuid4().hex[:24]


def _new_tool_id() -> str:
    return "toolu_" + uuid.uuid4().hex[:20]


def _json_loads(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def _flatten_text(content: Any) -> str:
    """Turn Anthropic content (str or block list) into plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return _flatten_text(content.get("text") or content.get("content"))
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") in (None, "text", "text_delta"):
                    parts.append(block.get("text") or "")
                elif block.get("type") == "tool_result":
                    parts.append(_flatten_text(block.get("content")))
        return "".join(parts)
    return str(content)


def _image_block(block: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    src = block.get("source") or block.get("image_url") or {}
    if isinstance(src, str):
        return {"type": "image_url", "image_url": {"url": src}}
    if not isinstance(src, dict):
        return None
    if src.get("type") == "base64" and src.get("data"):
        mime = src.get("media_type") or "image/png"
        return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{src['data']}"}}
    url = src.get("url")
    if url:
        return {"type": "image_url", "image_url": {"url": url}}
    return None


def _resolve_model(requested: str) -> str:
    name = (requested or "").strip()
    mapping = _json_loads(os.getenv("ANTHROPIC_MODEL_MAP", "") or "{}")
    if isinstance(mapping, dict) and name in mapping:
        return str(mapping[name])
    default = (os.getenv("ANTHROPIC_DEFAULT_MODEL") or os.getenv("DEFAULT_MODEL") or os.getenv("GEMINI_DEFAULT_MODEL") or FALLBACK_MODEL).strip()
    low = name.lower()
    if not name or low.startswith("claude") or low.startswith("anthropic"):
        return default
    return name


def _convert_messages(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Anthropic messages/system -> OpenAI chat messages."""
    out: List[Dict[str, Any]] = []
    system_text = _flatten_text(payload.get("system"))
    if system_text.strip():
        out.append({"role": "system", "content": system_text})

    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = (msg.get("role") or "user").lower()
        content = msg.get("content")

        if isinstance(content, str):
            out.append({"role": "assistant" if role == "assistant" else "user", "content": content})
            continue

        blocks = content if isinstance(content, list) else []

        if role == "assistant":
            texts: List[str] = []
            tool_calls: List[Dict[str, Any]] = []
            for block in blocks:
                if not isinstance(block, dict):
                    if isinstance(block, str):
                        texts.append(block)
                    continue
                btype = block.get("type")
                if btype == "text":
                    texts.append(block.get("text") or "")
                elif btype in ("tool_use", "server_tool_use", "function_call"):
                    tool_calls.append(
                        {
                            "id": block.get("id") or _new_tool_id(),
                            "type": "function",
                            "function": {
                                "name": block.get("name") or "",
                                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                            },
                        }
                    )
            entry: Dict[str, Any] = {"role": "assistant", "content": "\n".join(t for t in texts if t)}
            if tool_calls:
                entry["tool_calls"] = tool_calls
            out.append(entry)
            continue

        # user turn: may carry tool_result blocks that must become "tool" messages
        parts: List[Dict[str, Any]] = []
        tool_msgs: List[Dict[str, Any]] = []
        for block in blocks:
            if isinstance(block, str):
                parts.append({"type": "text", "text": block})
                continue
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in (None, "text"):
                parts.append({"type": "text", "text": block.get("text") or ""})
            elif btype == "image":
                img = _image_block(block)
                if img:
                    parts.append(img)
            elif btype == "tool_result":
                tool_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": block.get("tool_use_id") or "",
                        "content": _flatten_text(block.get("content")),
                    }
                )
            elif btype == "document":
                source = block.get("source") or {}
                if source.get("type") in ("base64", "url"):
                    doc = _image_block(block)
                    if doc:
                        parts.append(doc)
                else:
                    text = source.get("data") if source.get("type") == "text" else _flatten_text(block.get("content") or source.get("content"))
                    parts.append({"type": "text", "text": text or ""})

        out.extend(tool_msgs)
        if parts:
            if any(p.get("type") != "text" for p in parts):
                out.append({"role": "user", "content": parts})
            else:
                out.append({"role": "user", "content": "".join(p.get("text") or "" for p in parts)})

    return out


def _convert_tools(tools: Any) -> List[Dict[str, Any]]:
    converted: List[Dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name") or (tool.get("function") or {}).get("name")
        if not name:
            continue
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.get("description") or "",
                    "parameters": tool.get("input_schema") or tool.get("parameters") or {"type": "object", "properties": {}},
                },
            }
        )
    return converted


def _convert_tool_choice(choice: Any) -> Optional[Any]:
    if not choice:
        return None
    if isinstance(choice, str):
        return choice
    if not isinstance(choice, dict):
        return None
    ctype = choice.get("type")
    if ctype == "auto":
        return "auto"
    if ctype == "any":
        return "required"
    if ctype == "none":
        return "none"
    if ctype == "tool" and choice.get("name"):
        return {"type": "function", "function": {"name": choice["name"]}}
    return None


def _build_chat_payload(payload: Dict[str, Any], model: str) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "model": model,
        "messages": _convert_messages(payload),
        "stream": bool(payload.get("stream")),
    }
    if payload.get("max_tokens"):
        body["max_tokens"] = int(payload["max_tokens"])
    if payload.get("temperature") is not None:
        body["temperature"] = payload["temperature"]
    if payload.get("top_p") is not None:
        body["top_p"] = payload["top_p"]
    if payload.get("top_k") is not None:
        body["top_k"] = payload["top_k"]
    if payload.get("stop_sequences"):
        body["stop"] = payload["stop_sequences"]
    tools = _convert_tools(payload.get("tools"))
    if tools:
        body["tools"] = tools
        tool_choice = _convert_tool_choice(payload.get("tool_choice"))
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
    return body


def _map_stop_reason(finish_reason: Optional[str], has_tool_use: bool) -> str:
    if finish_reason in ("tool_calls", "function_call"):
        return "tool_use"
    if finish_reason == "length":
        return "max_tokens"
    if finish_reason == "content_filter":
        return "refusal"
    return "tool_use" if has_tool_use else "end_turn"


def _openai_to_anthropic(data: Dict[str, Any], model: str, message_id: str) -> Dict[str, Any]:
    choice = (data.get("choices") or [{}])[0] or {}
    message = choice.get("message") or {}
    content: List[Dict[str, Any]] = []

    text = message.get("content")
    if isinstance(text, list):
        text = _flatten_text(text)
    if text:
        content.append({"type": "text", "text": text})

    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        content.append(
            {
                "type": "tool_use",
                "id": call.get("id") or _new_tool_id(),
                "name": fn.get("name") or "tool",
                "input": _json_loads(fn.get("arguments")),
            }
        )

    has_tool = any(block.get("type") == "tool_use" for block in content)
    if not content:
        content.append({"type": "text", "text": ""})

    usage = data.get("usage") or {}
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": _map_stop_reason(choice.get("finish_reason"), has_tool),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def _sse(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _anthropic_stream(openai_response: Any, model: str, message_id: str) -> AsyncIterator[str]:
    yield _sse(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )

    text_index: Optional[int] = None
    next_index = 0
    tool_blocks: Dict[int, int] = {}
    finish_reason: Optional[str] = None
    output_tokens = 0
    buffer = ""

    try:
        async for chunk in openai_response.body_iterator:
            piece = chunk.decode("utf-8", "ignore") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            if not piece:
                continue
            buffer += piece
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                if obj.get("error"):
                    yield _sse(
                        "error",
                        {
                            "type": "error",
                            "error": {"type": "api_error", "message": str(obj["error"])},
                        },
                    )
                    continue
                usage = obj.get("usage") or {}
                if usage:
                    output_tokens = int(usage.get("completion_tokens") or output_tokens)
                for choice in obj.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
                    text_delta = delta.get("content")
                    if isinstance(text_delta, list):
                        text_delta = _flatten_text(text_delta)
                    if text_delta:
                        if text_index is None:
                            text_index = next_index
                            next_index += 1
                            yield _sse(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": text_index,
                                    "content_block": {"type": "text", "text": ""},
                                },
                            )
                        yield _sse(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": text_index,
                                "delta": {"type": "text_delta", "text": text_delta},
                            },
                        )
                    for call in delta.get("tool_calls") or []:
                        key = call.get("index", 0)
                        fn = call.get("function") or {}
                        if key not in tool_blocks:
                            block_index = next_index
                            next_index += 1
                            tool_blocks[key] = block_index
                            yield _sse(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": block_index,
                                    "content_block": {
                                        "type": "tool_use",
                                        "id": call.get("id") or _new_tool_id(),
                                        "name": fn.get("name") or "tool",
                                        "input": {},
                                    },
                                },
                            )
                        arguments = fn.get("arguments")
                        if arguments:
                            yield _sse(
                                "content_block_delta",
                                {
                                    "type": "content_block_delta",
                                    "index": tool_blocks[key],
                                    "delta": {"type": "input_json_delta", "partial_json": arguments},
                                },
                            )
    except Exception as exc:
        yield _sse("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)[:200]}})

    if text_index is not None:
        yield _sse("content_block_stop", {"type": "content_block_stop", "index": text_index})
    for block_index in sorted(tool_blocks.values()):
        yield _sse("content_block_stop", {"type": "content_block_stop", "index": block_index})

    yield _sse(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": _map_stop_reason(finish_reason, bool(tool_blocks)),
                "stop_sequence": None,
            },
            "usage": {"output_tokens": output_tokens},
        },
    )
    yield _sse("message_stop", {"type": "message_stop"})


def _error(status: int, err_type: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"type": "error", "error": {"type": err_type, "message": message}},
    )


def _make_request(chat_body: Dict[str, Any], incoming: Any) -> ASGIRequest:
    raw = json.dumps(chat_body, ensure_ascii=False).encode("utf-8")
    headers = [(b"content-type", b"application/json")]
    for key in ("authorization", "x-api-key"):
        try:
            value = incoming.headers.get(key)
        except Exception:
            value = None
        if value:
            headers.append((key.encode(), value.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 0),
        "server": ("proxy", 80),
    }
    sent = False

    async def receive() -> Dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": raw, "more_body": False}

    return ASGIRequest(scope, receive)


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #
def register(app: Any, chat_handler: Any) -> None:
    """Attach Anthropic-compatible routes to the FastAPI app."""

    @app.post("/v1/messages")
    async def anthropic_messages(request: Request):
        try:
            payload = await request.json()
        except Exception:
            return _error(400, "invalid_request_error", "request body must be valid JSON")
        if not isinstance(payload, dict):
            return _error(400, "invalid_request_error", "request body must be a JSON object")
        if not payload.get("messages"):
            return _error(400, "invalid_request_error", "messages: field required")

        model = _resolve_model(payload.get("model") or "")
        chat_body = _build_chat_payload(payload, model)
        if not chat_body.get("messages"):
            return _error(400, "invalid_request_error", "messages produced no content")
        chat_body.setdefault("max_tokens", 4096)

        message_id = _new_message_id()
        fake = _make_request(chat_body, request)
        try:
            upstream = await chat_handler(fake)
        except Exception as exc:  # pragma: no cover - defensive
            return _error(502, "api_error", f"gateway failure: {exc}")

        status = getattr(upstream, "status_code", 500)

        if chat_body["stream"] and status < 400:
            return StreamingResponse(
                _anthropic_stream(upstream, model, message_id),
                media_type="text/event-stream",
                headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
            )

        body = getattr(upstream, "body", b"") or b""
        try:
            data = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body))
        except Exception:
            data = {}

        if status >= 400:
            detail = data.get("error") if isinstance(data, dict) else None
            message = ""
            if isinstance(detail, dict):
                message = detail.get("message") or json.dumps(detail, ensure_ascii=False)
            elif detail:
                message = str(detail)
            if not message:
                message = f"upstream returned HTTP {status}"
            err_type = "invalid_request_error" if status < 500 else "api_error"
            return _error(status, err_type, message)

        if chat_body["stream"]:
            # upstream refused to stream, still answer with a single-shot message
            return JSONResponse(_openai_to_anthropic(data, model, message_id))

        return JSONResponse(_openai_to_anthropic(data, model, message_id))

    @app.post("/v1/messages/count_tokens")
    async def anthropic_count_tokens(request: Request):
        try:
            payload = await request.json()
        except Exception:
            return _error(400, "invalid_request_error", "request body must be valid JSON")
        if not isinstance(payload, dict):
            return _error(400, "invalid_request_error", "request body must be a JSON object")
        messages = _convert_messages(payload)
        blob = json.dumps(messages, ensure_ascii=False) + " " + json.dumps(_convert_tools(payload.get("tools")), ensure_ascii=False)
        return JSONResponse({"input_tokens": max(1, len(blob) // 4)})
