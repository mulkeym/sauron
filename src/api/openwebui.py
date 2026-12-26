"""Translate between Open WebUI's chat format and Sauron's answers.

Open WebUI treats Sauron as an ordinary model. Its connection must send the
X-Sauron-Task header: empty for a person's question, and the job name for
background work such as writing chat titles.
"""
from __future__ import annotations

import asyncio

from src.config import settings
from src.generation import llm_client
from src.generation.reasoning import final_text

TASK_HEADER = "x-sauron-task"
# Thinking shares this allowance with the visible reply.
TASK_MAX_TOKENS = 4096


def message_text(content) -> str:
    """The typed text of a message, whether it is plain or has pictures attached."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(part["text"] for part in content
                     if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))


def is_open_webui(headers) -> bool:
    return TASK_HEADER in headers


def task_name(headers) -> str:
    """The background job Open WebUI wants done, or '' for a person's question."""
    return headers.get(TASK_HEADER, "").strip()


async def run_task(messages: list[dict]) -> str:
    """Do Open WebUI's own job (title, tags, suggestions) without searching documents."""
    reply = final_text(await asyncio.to_thread(
        llm_client._call_llm, messages, model=settings.vllm_model_name, temperature=0.1, max_tokens=TASK_MAX_TOKENS))
    if not reply:
        raise llm_client.LLMError("The model returned no final answer for an Open WebUI job")
    return reply
