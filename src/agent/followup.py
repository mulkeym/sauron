"""Tell a new question from a follow-up such as "explain step 2", and complete the follow-up.

This is the only place where a conversation counts. A question that stands alone is
searched and answered as if it were the first one, whatever was said before. Earlier
answers only tell what a follow-up is about. They are never evidence.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import NamedTuple

from src.generation.llm_client import generate

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 1000
LAST_ANSWER_CHARS = 12_000
OLDER_MESSAGE_CHARS = 2_000
MAX_MESSAGES = 8

_IMAGE = re.compile(r"!\[(?:\\.|[^\]\\\n])*\]\([^)\n]*\)")
# Words that point at something said before. "The files that are available" does not.
_POINTS = re.compile(r"\b(?:it|its|this|these|those|them|they|their|same|others?|else|above|earlier|previous|former|latter)\b"
                     r"|\bthat\b(?=[\s?.!]*$)", re.I)
# "Show me the diagrams" can mean those of the last answer, unless it says that all are meant.
_WHOLE = re.compile(r"\b(?:all|every|available|stored|files|documents|docs|(?:you|we|i) (?:have|got))\b", re.I)
_REPLY = re.compile(r"\W*(?:(?P<new>new)\b(?!-)|follow[- ]?up\b\W*?(?:[:\n]|$)[\s*:]*(?P<question>.*))", re.I | re.S)

SYSTEM_PROMPT = """You get a conversation and the user's last message. Decide whether that message can be understood without the conversation.

Reply with the single word NEW if it names what it is about, as in "show the login diagram" or "is there anything about backups?". This holds even if the conversation was about something else, or about the same thing. Thanks or a greeting before a question change nothing.

It is a follow-up if it needs the conversation, because it
- points at something in it: "step 2", "it", "the second one", "this diagram"
- leaves out what it is about: "what are the prerequisites?", "and for several devices?", "show me the diagrams"
- wants the last answer again or in another form: "shorter please", "try again"
- answers a question that the assistant asked.
Then reply FOLLOW-UP: and the message rewritten as one complete request that makes sense without the conversation.

Rules for rewriting: Take over from the conversation only what the message leaves out. Keep what the user wants done with it: a request for a list stays a request for a list, and a wish for a shorter answer stays in the request. Keep product names, versions and environment exactly. Do not answer it and do not add facts.

Reply with NEW or with FOLLOW-UP: and the request, and nothing else."""


class Asked(NamedTuple):
    question: str
    stands_alone: bool  # nothing said before has to be attached to it


def _names_it_all(question: str) -> bool:
    """A request for a list that code recognizes. A model turned "list files" into a how-to question."""
    from src.agent.strategies.metadata_catalog import file_list_question
    from src.figures.service import every_diagram_question
    if _POINTS.search(question):
        return False
    return bool(file_list_question(question)) or every_diagram_question(question) and bool(_WHOLE.search(question))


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


async def resolve(question: str, conversation: list[dict] | None) -> Asked:
    """The question to search for. If it can't be told, it is the typed one, not standing alone."""
    if not any(m.get("role") == "user" and m.get("content") for m in conversation or []) or _names_it_all(question):
        return Asked(question, True)
    if len(question) > MAX_QUESTION_CHARS:
        return Asked(question, False)  # Pasted output can't be repeated reliably.
    prompt = f"Conversation:\n\n{_transcript(conversation)}\n\nUser's last message:\n{question}"
    try:
        # Thinking shares the output allowance, so it is far larger than a question.
        reply = await asyncio.to_thread(generate, SYSTEM_PROMPT, prompt, temperature=0.0, max_tokens=4096)
    except Exception as exc:  # Resolving a follow-up must never stop the question being answered.
        logger.warning("Follow-up was searched as typed: %s", type(exc).__name__)
        return Asked(question, False)
    found = _REPLY.match(reply)
    if found and found["new"]:
        return Asked(question, True)
    complete = (found["question"] if found else "").strip()
    if len(complete) > 1 and complete[0] == complete[-1] == '"':
        complete = complete[1:-1].strip()
    if not 0 < len(complete) <= MAX_QUESTION_CHARS:
        logger.warning("Follow-up was searched as typed: unusable reply")
        return Asked(question, False)
    # Line breaks carry meaning: "Product: X" ends where its line does.
    return Asked(question if complete.split() == question.split() else complete, True)
