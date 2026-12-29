"""Turn a follow-up such as "explain step 2" into a question that stands alone.

Earlier answers are used only to work out what is being asked. They are never
evidence: the rewritten question is searched and answered from documents.
"""
from __future__ import annotations

import asyncio
import logging
import re

from src.generation.llm_client import generate

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 1000
LAST_ANSWER_CHARS = 12_000
OLDER_MESSAGE_CHARS = 2_000
MAX_MESSAGES = 8

_IMAGE = re.compile(r"!\[(?:\\.|[^\]\\\n])*\]\([^)\n]*\)")

SYSTEM_PROMPT = (
    "Rewrite the user's last message as one complete question that makes sense without the conversation. "
    "Keep product names, versions and environment exactly. Do not answer it and do not add facts. "
    "If it is already complete, return it unchanged. Return only the question."
)


def _transcript(conversation: list[dict]) -> str:
    recent = [m for m in conversation if m.get("content")][-MAX_MESSAGES:]
    last_answer = max((i for i, m in enumerate(recent) if m["role"] == "assistant"), default=-1)
    lines = []
    for index, message in enumerate(recent):
        text = _IMAGE.sub("", message["content"]).strip()
        limit = LAST_ANSWER_CHARS if index == last_answer else OLDER_MESSAGE_CHARS
        speaker = "Assistant" if message["role"] == "assistant" else "User"
        lines.append(f"{speaker}: {text[:limit]}")
    return "\n\n".join(lines)


async def standalone_question(question: str, conversation: list[dict]) -> str:
    """Return a self-contained version of the question, or the original if unsure."""
    if len(question) > MAX_QUESTION_CHARS or not any(
            m.get("role") == "assistant" and m.get("content") for m in conversation):
        return question
    prompt = f"Conversation:\n\n{_transcript(conversation)}\n\nUser's last message:\n{question}"
    try:
        # Thinking shares the output allowance, so it is far larger than a question.
        reply = await asyncio.to_thread(generate, SYSTEM_PROMPT, prompt, temperature=0.0, max_tokens=4096)
    except Exception as exc:  # Resolving a follow-up must never stop the question being answered.
        logger.warning("Follow-up was searched as typed: %s", type(exc).__name__)
        return question
    rewritten = reply.strip()
    # Line breaks carry meaning: "Product: X" ends where its line does.
    if rewritten.split() == question.split() or not 0 < len(rewritten) <= MAX_QUESTION_CHARS:
        return question
    return rewritten
