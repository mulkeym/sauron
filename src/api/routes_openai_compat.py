# src/api/routes_openai_compat.py
"""OpenAI-compatible /v1/chat/completions endpoint.

Wraps the RAG pipeline behind the OpenAI chat completions format so any
OpenAI-compatible client can query the knowledge base as a drop-in replacement.
"""
import time
import uuid

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from src.branding import brand
from src.api import openwebui, openwebui_stream
from src.api.routes_ingest import get_vector_store, get_schema_registry, get_metadata_store
from src.documents_page.chat import answer as page_answer, without_page
from src.documents_page.links import without_links
from src.generation.rag_chain import agent_query

router = APIRouter(prefix="/v1", tags=["openai-compat"])


class ChatMessage(BaseModel):
    role: str
    # A list when a picture is attached; empty when the message is a tool call.
    content: str | list | None = None


class ChatCompletionRequest(BaseModel):
    model: str = "sauron"
    messages: list[ChatMessage]
    temperature: float = 0.1
    max_tokens: int = 2048
    stream: bool = False


def _completion(model: str, answer: str, *, question: str = "", **extra) -> dict:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        **extra,
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": answer,
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": len(question.split()),
            "completion_tokens": len(answer.split()),
            "total_tokens": len(question.split()) + len(answer.split()),
        },
    }


def _event_stream(events) -> StreamingResponse:
    return StreamingResponse(events, media_type="text/event-stream", headers=openwebui_stream.HEADERS)


@router.get("/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {
                "id": "sauron",
                "object": "model",
                "created": int(time.time()),
                "owned_by": "local",
                # Open WebUI shows this name. Without one, it shows the id.
                **({} if brand.own else {"name": str(brand)}),
            }
        ],
    }


@router.post("/chat/completions")
async def chat_completions(
    payload: ChatCompletionRequest,
    http: Request,
    authorization: str = Header(default=""),
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    # Application credentials never grant document access on their own. Use
    # the same user identity and configured forwarding rules as the MCP endpoint.
    from src.mcp.auth import identify, MCPAuthenticationError
    try:
        identity = await identify(dict(http.headers))
    except MCPAuthenticationError as exc:
        # Chat programs show the message of an "error", as OpenAI sends it.
        return JSONResponse({"detail": str(exc), "error": {"message": str(exc), "type": "authentication_error"}}, status_code=exc.status_code)
    user_groups = identity.groups
    agent_id = identity.agent_id or identity.username

    from src.generation.llm_client import LLMError, LLMOutputLimitError, llm_session
    try:
        task = openwebui.task_name(http.headers)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if task:
        try:
            with llm_session(headers=http.headers, agent_id=agent_id):
                reply = await openwebui.run_task([m.model_dump() for m in payload.messages], task)
        except LLMError as exc:
            raise HTTPException(status_code=502, detail="The model did not complete this job.") from exc
        if payload.stream:
            return _event_stream(openwebui_stream.stream_text(payload.model, reply))
        return _completion(payload.model, reply)

    if identity.no_access:
        if payload.stream:
            return _event_stream(openwebui_stream.stream_text(payload.model, identity.no_access))
        return _completion(payload.model, identity.no_access)

    # Extract the last user message as the question
    question = ""
    last_user_index = -1
    for index in range(len(payload.messages)-1, -1, -1):
        msg = payload.messages[index]
        if msg.role == "user":
            question = openwebui.message_text(msg.content)
            last_user_index = index
            break

    if last_user_index < 0:
        raise HTTPException(status_code=400, detail="No user message found")
    if not question.strip():
        raise HTTPException(status_code=400, detail=f"Type a question to search the documents. {brand} can't read pictures attached to a chat.")
    about_page = await page_answer(question, identity, get_metadata_store())
    if about_page is not None:
        if payload.stream:
            return _event_stream(openwebui_stream.stream_text(payload.model, about_page))
        return _completion(payload.model, about_page, question=question)
    history = without_page([{"role": m.role, "content": without_links(openwebui.message_text(m.content))}
                            for m in payload.messages[:last_user_index] if m.role in ("user", "assistant")])

    if payload.stream:
        return _event_stream(openwebui_stream.stream_answer(
            question=question, conversation=history, groups=user_groups, identity=identity,
            headers=http.headers, model=payload.model))

    from src.audit.activity import query_activity_span

    try:
        async with query_activity_span(
            source="openai", tool="chat.completions",
            username=identity.username, user_groups=list(user_groups),
            query_text=question,
        ) as span:
            result = await agent_query(
                question=question, conversation=history,
                user_groups=user_groups,
                vector_store=get_vector_store(),
                schema_registry=get_schema_registry(),
                metadata_store=get_metadata_store(),
                session_headers=http.headers,
                agent_id=agent_id,
            )
            span.strategy = result.query_type or ("cache" if result.cached else "")
            span.cache_hit = bool(result.cached)
    except LLMOutputLimitError as exc:
        raise HTTPException(status_code=502, detail=openwebui.TOO_LONG) from exc

    answer, images = await openwebui.plain_answer(result, user_groups, get_metadata_store())
    return _completion(payload.model, answer, question=question, sauron_images=images)
