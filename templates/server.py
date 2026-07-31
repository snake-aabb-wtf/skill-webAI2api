"""
web2api — OpenAI-compatible proxy for any web chat tool.
"""
import os
import json
import time
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel, Field
from typing import Optional, Union, Any

# Load .env FIRST — adapter construction below reads env vars (COOKIES, TARGET_URL, HAR_PATH)
load_dotenv()

# ── Adapter loading ─────────────────────────────────────────────────
# Supports both HTTP (ChatAdapter) and WebSocket (WebSocketChatAdapter).
# The adapter module (adapter.py or ws_adapter.py) must expose an `adapter`
# instance that implements:
#   convert_request(messages, stream, tools, tool_choice, **kwargs) → dict
#   send_request(payload) → dict (OpenAI format)
#   stream_request(payload) → AsyncGenerator[bytes]
# AI will replace this import block with the correct adapter at generation time.

HAR_PATH = os.getenv("HAR_PATH", "")

if os.path.exists(HAR_PATH):
    # Auto-configure from HAR file
    from har_parser import parse_har
    analysis = parse_har(HAR_PATH)
    if analysis.has_websocket:
        from ws_adapter import WebSocketChatAdapter
        adapter = WebSocketChatAdapter(
            ws_url=analysis.ws.ws_url,
            headers=analysis.headers,
            supported_params=analysis.supported_params,
        )
        adapter.send_template = analysis.ws.send_template
        adapter.input_field = analysis.ws.input_field
        adapter.receive_field = analysis.ws.receive_field
        adapter.receive_is_streaming = analysis.ws.receive_is_streaming
        adapter.type_field = analysis.ws.type_field
        adapter.extra_send_fields = analysis.ws.extra_send_fields
        adapter.init_messages = analysis.ws.init_messages
    else:
        from adapter import ChatAdapter
        adapter = ChatAdapter(
            cookies=analysis.cookies,
            base_url=analysis.base_url,
            supported_params=analysis.supported_params,
        )
        adapter.chat_endpoint = analysis.chat_endpoint
else:
    # Manual configuration via env vars (default mode)
    from adapter import ChatAdapter
    adapter = ChatAdapter(
        cookies=os.getenv("COOKIES", ""),
        base_url=os.getenv("TARGET_URL", "https://chat.example.com"),
    )

# ── Configuration ──────────────────────────────────────────────────
TARGET_URL = getattr(adapter, 'base_url', os.getenv("TARGET_URL", "https://chat.example.com"))
MODEL_NAME = os.getenv("MODEL_NAME", "gpt-4o")
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))
API_KEY = os.getenv("API_KEY", "sk-web2api-placeholder")
DSML_ENABLED = os.getenv("DSML_ENABLED", "true").lower() in ("true", "1", "yes")

# ── FastAPI App ─────────────────────────────────────────────────────
app = FastAPI(title="web2api", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Pydantic Models ─────────────────────────────────────────────────
class ContentPart(BaseModel):
    type: str
    text: Optional[str] = None


class ChatMessage(BaseModel):
    role: str
    content: Union[str, list[ContentPart]]


class ToolFunction(BaseModel):
    name: str
    description: Optional[str] = None
    parameters: Optional[dict] = None

class Tool(BaseModel):
    type: str = "function"
    function: ToolFunction

class ChatCompletionRequest(BaseModel):
    model: str = MODEL_NAME
    messages: list[ChatMessage]
    stream: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    top_p: Optional[float] = None
    stop: Optional[Union[str, list[str]]] = None
    presence_penalty: Optional[float] = None
    frequency_penalty: Optional[float] = None
    seed: Optional[int] = None
    n: Optional[int] = None
    user: Optional[str] = None
    tools: Optional[list[Tool]] = None
    tool_choice: Optional[Union[str, dict]] = None


# OpenAI params forwarded to the adapter (which only passes through the
# ones in adapter.supported_params — everything else is dropped there).
PASSTHROUGH_PARAMS = [
    "temperature", "max_tokens", "top_p", "stop",
    "presence_penalty", "frequency_penalty", "seed", "n", "user",
]


# ── Auth middleware ────────────────────────────────────────────────
# API key check — ENABLED by default. Clients must send
# `Authorization: Bearer <API_KEY>` (set API_KEY in .env).
@app.middleware("http")
async def auth_middleware(request, call_next):
    if request.url.path.startswith("/v1/"):
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {API_KEY}":
            return JSONResponse(
                status_code=401,
                content={
                    "error": {
                        "message": "invalid or missing API key",
                        "type": "auth_error",
                        "code": 401,
                    }
                },
            )
    return await call_next(request)


# ── Endpoints ───────────────────────────────────────────────────────
@app.get("/v1/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {
                "id": MODEL_NAME,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "web2api",
            }
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: ChatCompletionRequest):
    # ContentPart objects → plain dicts so the adapter can read them via .get()
    messages = []
    for m in request.messages:
        content = m.content
        if isinstance(content, list):
            content = [p.model_dump() for p in content]
        messages.append({"role": m.role, "content": content})
    stream = request.stream

    # Convert tools to dict if present
    tools_dict = None
    if request.tools:
        tools_dict = [t.model_dump() for t in request.tools]

    # Forward OpenAI sampling params as kwargs; adapter passes through
    # only those in its supported_params list.
    kwargs = {}
    for param in PASSTHROUGH_PARAMS:
        val = getattr(request, param, None)
        if val is not None:
            kwargs[param] = val

    payload = adapter.convert_request(
        messages, stream=stream,
        tools=tools_dict,
        tool_choice=request.tool_choice,
        **kwargs,
    )

    if stream:
        return StreamingResponse(
            adapter.stream_request(payload),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        try:
            return await adapter.send_request(payload)
        except Exception as e:
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "message": f"Upstream error: {str(e)}",
                        "type": "upstream_error",
                        "code": 502,
                    }
                },
            )


@app.get("/health")
async def health():
    return {"status": "ok", "target": TARGET_URL, "model": MODEL_NAME}


# ── Main ────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print(f"web2api proxy running on http://{HOST}:{PORT}")
    print(f"  Target: {TARGET_URL}")
    print(f"  Model:  {MODEL_NAME}")
    print(f"  Stream: supported")
    print(f"  DSML:   {'enabled' if DSML_ENABLED else 'disabled'} (tool calling via prompt injection)")
    if API_KEY == "sk-web2api-placeholder":
        print("[WARN] Using default API_KEY 'sk-web2api-placeholder' — set API_KEY in .env!")
    print(f"\n  Test with:")
    print(f'    curl http://localhost:{PORT}/v1/chat/completions \\')
    print(f'      -H "Content-Type: application/json" \\')
    print(f'      -H "Authorization: Bearer {API_KEY}" \\')
    print(f'      -d \'{{"model":"{MODEL_NAME}","messages":[{{"role":"user","content":"Hello"}}]}}\'')
    uvicorn.run(app, host=HOST, port=PORT)
