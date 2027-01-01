"""The answer to "my documents". Written here, so no model can change the link or give it away."""
from __future__ import annotations

import html
import re

from src.branding import brand, branded
from src.datasets.access import managed
from src.documents_page import links

WORDS = {"my documents", "manage my documents", "upload documents"}

OFF = "The page for managing documents isn't set up yet. An administrator can turn it on in Sauron, under Settings → My documents."
NOTHING = ("You don't manage any dataset, so there is nothing to upload or change here. Ask an administrator if you should "
           "look after one. You can ask questions about all documents that are shared with you.")
CANNOT_READ = ("You are in a group that manages documents, but in none that can read them, and managing takes both. "
               "Ask an administrator to add you to a group that can read them.")


def _plain(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()#+!|~])", r"\\\1", html.escape(" ".join(text.split()), quote=False))


def asks_for_page(text: str) -> bool:
    """Only the words alone ask for the page."""
    return text.strip().rstrip(".!").lower() in WORDS


def without_page(messages: list[dict]) -> list[dict]:
    """A conversation without the requests for this page and their answers, which say nothing about the documents."""
    kept, asked = [], False
    for message in messages:
        if message["role"] == "user":
            asked = asks_for_page(message["content"])
        if not asked:
            kept.append(message)
    return kept


async def answer(question: str, identity, store) -> str | None:
    """None if this is a question about the documents."""
    if not asks_for_page(question):
        return None
    if not links.enabled():
        return branded(OFF)
    found = await managed(store, identity.groups)
    if not found.datasets:
        return CANNOT_READ if found.reader_missing else NOTHING
    url = await links.new_link(store, identity.username, identity.groups)
    names = "\n".join(f"- {_plain(d.name)}" for d in found.datasets)
    return (f"**[Open My documents]({url})**\n\nThere you can add, replace and delete files, and see what {brand} has read. "
            f"You manage:\n\n{names}\n\nThe link is only for you. It works once, within 10 minutes. For a new one, write "
            "`my documents` again.")
