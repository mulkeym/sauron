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
from src.branding import branded
from src.config import settings
from src.documents_page.links import without_links
from src.figures.presentation import inline_images, present_answer, replaced
from src.figures.service import image_bytes
from src.generation import llm_client
from src.generation.reasoning import final_text

TASK_HEADER = "x-sauron-task"
# Thinking shares this allowance with the visible reply.
TASK_MAX_TOKENS = 4096
# Open WebUI asks for "concrete actions" the user might want next. It doesn't know that this
# assistant only answers questions, and one click sends a suggestion.
ABOUT_SUGGESTIONS = """### About this assistant (this outranks the guidelines above):
All this assistant, Sauron, does is answer from the documents in its library. It can:
- explain, find, quote, summarize or compare what the documents say
- list its files
- show the diagrams in the documents, or redraw one in Mermaid
It can't add, delete, rename, open, send, download or export files, create links, run commands, look at or change devices, search the internet, or set up alerts.
- Suggest only messages it can probably answer from the documents this chat is about. Stay close to what its answers mention.
- Suggest nothing about general knowledge, the user's own company, or what an answer says the documents don't cover.
- Suggest nothing about managing files, the "My documents" page, its link or its limits.
- After a list of files, suggest questions about the files in it, such as a summary or the diagrams of one by name.
- If the chat has neither an answer from a document nor a list of files yet, suggest only "list files".
- Suggest a diagram only if the chat shows or names one, or lists a drawing file.
- Never suggest again what the user already asked.
Fewer suggestions, or an empty array, are better than one it can't answer. Reply only with the JSON object."""


def message_text(content) -> str:
    """The typed text of a message, whether it is plain or has pictures attached."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(part["text"] for part in content
                     if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))


def _without_links(content):
    if isinstance(content, str):
        return without_links(content)
    if isinstance(content, list):
        return [{**part, "text": without_links(part["text"])} if isinstance(part, dict) and isinstance(part.get("text"), str) else part
                for part in content]
    return content


def is_open_webui(headers) -> bool:
    return TASK_HEADER in headers


def task_name(headers) -> str:
    """The background job Open WebUI wants done, or '' for a person's question.

    Older versions send the placeholder itself. Treating that as a job would
    answer every question without looking at a single document.
    """
    name = headers.get(TASK_HEADER, "").strip()
    if name and not re.fullmatch(r"[a-z_]{1,64}", name):
        raise ValueError("Open WebUI did not fill in the X-Sauron-Task header. Its value must be exactly {{TASK}}, "
                         "and Open WebUI must be version 0.11.0 or newer.")
    return name


def _with_note(message: dict, note: str) -> dict:
    content = message.get("content")
    if isinstance(content, list):
        return {**message, "content": [*content, {"type": "text", "text": note}]}
    return {**message, "content": f"{content or ''}\n{note}"}


async def run_task(messages: list[dict], task: str = "") -> str:
    """Do Open WebUI's own job (title, tags, suggestions) without searching documents."""
    messages = [{**m, "content": _without_links(m.get("content"))} for m in messages]
    if task == "follow_up_generation" and messages:
        # At the end, after the text of the chat, which can come from documents.
        messages[-1] = _with_note(messages[-1], branded(ABOUT_SUGGESTIONS))
    reply = final_text(await asyncio.to_thread(
        llm_client._call_llm, messages, model=settings.vllm_model_name, temperature=0.1, max_tokens=TASK_MAX_TOKENS))
    if not reply:
        raise llm_client.LLMError("The model returned no final answer for an Open WebUI job")
    return reply


TOO_LONG = ("The model reached its output limit before the answer was finished, so no part of it is shown. Ask for a "
            "smaller part, or have an administrator raise the answer output limit or lower the thinking level.")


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


def without_outside_media(text: str) -> str:
    """Turn images into links and disable media tags, so showing text contacts no other site.

    This applies inside code too. Deciding what is code here could differ from
    Open WebUI's reading, and a document could be written to exploit that.
    """
    has_definitions = re.search(r"(?m)^\s*\[[^\]\n]+\]:", text)
    text = re.sub(r"!(?=\[)" if has_definitions else r"!(?=\[(?:\\.|[^\]\\])*\]\()", "", text)
    return re.sub(r"<(?=\s*/?\s*(?:img|video|audio|iframe|source|embed|object|file)\b)", "&lt;", text, flags=re.IGNORECASE)


def _source_name(citation, used: set[str]) -> str:
    """A name no other source in this answer has, and that is not taken for a web address."""
    label = re.sub(r"^(?:\s*https?:/*)+", "", citation_label(citation), flags=re.IGNORECASE).strip() or "Source"
    if label.lower().startswith("http"):
        label = "File: " + label
    name, copy = label, 1
    while name in used:
        copy += 1
        name = f"{label} ({copy})"
    used.add(name)
    return name


def source_events(citations: list) -> list[dict]:
    """One Open WebUI source per citation, in the order the answer numbers them.

    Never include a web address, not even as a name: the browser would send it
    to an outside icon service. Names must differ, because Open WebUI labels [n]
    with the nth different name.
    """
    events, used = [], set()
    for ordinal, citation in enumerate(citations, 1):
        name = _source_name(citation, used)
        source_id = f"source-{ordinal}"
        events.append({"event": {"type": "source", "data": {
            "source": {"id": source_id, "name": name},
            "document": [without_outside_media(citation.snippet)],
            "metadata": [{"source": source_id, "name": name}],
        }}})
    return events


async def answer_parts(answer: str, citations: list, images: list[dict], groups: list[str], metadata_store) -> list[str]:
    """Split an answer into pieces to send, each diagram whole and in its own piece.

    Open WebUI saves a diagram only when it arrives complete in one piece.
    """
    answer = without_outside_media(answer)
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
