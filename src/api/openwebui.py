"""Translate between Open WebUI's chat format and Sauron's answers.

Open WebUI treats Sauron as an ordinary model. Its connection must send the
X-Sauron-Task header: empty for a person's question, and the job name for
background work such as writing chat titles.
"""
from __future__ import annotations

import asyncio
import base64
import re
import secrets

from src.citations import citation_label, citation_markdown, numbered_citations, render_citations
from src.config import settings
from src.figures.presentation import inline_images, present_answer, replaced
from src.figures.service import image_bytes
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


def limitations(warnings: list[str]) -> str:
    return "\n\nEvidence limitations:\n" + "\n".join("- " + w for w in warnings)


async def plain_answer(result, groups: list[str], metadata_store) -> tuple[str, list[dict]]:
    """The whole answer as Markdown, for apps that do not take Open WebUI's events."""
    illustrated, images = await present_answer(result.answer, result.images, groups, metadata_store)
    text = render_citations(illustrated, result.citations)
    if result.citations:
        text += "\n\n---\n**Sources:**\n" + "".join(f"- {citation_markdown(c)}\n" for c in result.citations)
    if result.warnings:
        text += limitations(result.warnings)
    return text, images


def source_events(citations: list) -> list[dict]:
    """One Open WebUI source per citation, in the order the answer numbers them.

    Never include a web address, not even as a name: the browser would send it
    to an outside icon service.
    """
    events = []
    for ordinal, citation in enumerate(citations, 1):
        name = re.sub(r"^(?:\s*https?:/*)+", "", citation_label(citation), flags=re.IGNORECASE) or "Source"
        source_id = f"source-{ordinal}"
        events.append({"event": {"type": "source", "data": {
            "source": {"id": source_id, "name": name},
            "document": [citation.snippet],
            "metadata": [{"source": source_id, "name": name}],
        }}})
    return events


async def answer_parts(answer: str, citations: list, images: list[dict], groups: list[str], metadata_store) -> list[str]:
    """Split an answer into pieces to send, each diagram whole and in its own piece.

    Open WebUI saves a diagram only when it arrives complete in one piece.
    """
    if not settings.openwebui_inline_diagrams:
        illustrated, _ = await present_answer(answer, images, groups, metadata_store)
        return [numbered_citations(illustrated, citations)]

    # Position diagrams with short stand-ins, so text handling never runs over
    # megabytes of image data. The random part cannot occur in an answer.
    token = secrets.token_hex(8)
    data, placed = {}, []
    for ordinal, ref in enumerate(images):
        try:
            raw, current = await image_bytes(ref["doc_id"], ref["figure_id"], groups, metadata_store, ref.get("variant", "preview"))
        except (OSError, ValueError):
            continue  # No longer available to this person.
        if replaced(ref, current):
            continue
        stand_in = f"diagram-{token}-{ordinal}"
        data[stand_in] = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
        placed.append({**ref, "stand_in": stand_in})
    text = numbered_citations(inline_images(answer, placed, url_field="stand_in"), citations)
    pieces = re.split(rf"(!\[(?:\\.|[^\]\\\n])*\]\(diagram-{token}-\d+\))", text)
    return [re.sub(rf"\((diagram-{token}-\d+)\)$", lambda m: f"({data[m[1]]})", piece) for piece in pieces if piece]
