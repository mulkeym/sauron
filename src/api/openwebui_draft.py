"""Turn what the model is writing into a draft that is safe to show.

The checked answer is sent separately. A draft only shows that work is going on,
so it leaves out anything that could be taken for more than that: source numbers,
a refusal's own guesses, pictures and page elements.
"""
from __future__ import annotations

import re

from src.branding import branded
from src.citations import numbered_citations

NOTICE = "*This is a draft. Sauron has not checked it yet. The checked answer appears below when it's ready.*\n\n"
AGAIN = "\n\n---\n\n*Sauron is writing this again, so ignore the draft above.*\n\n"

_TAGS = "img|video|audio|iframe|source|embed|object|file|details|summary|think|thinking|reason|reasoning|thought"
_SOURCES = re.compile(r"[ \t]*\[E[A-Za-z0-9_-]+(?:\s*,\s*E[A-Za-z0-9_-]+)*\]")
_TAG = re.compile(rf"<(?=\s*/?\s*(?:(?:{_TAGS})\b|source))", re.IGNORECASE)
# The end of the text so far, while it could still turn into one of the above.
_MAYBE_SOURCE = re.compile(r"(?:[ \t]*\[(?:E[A-Za-z0-9_,\s-]{0,200})?|[ \t]+)$")
_MAYBE_UNSAFE = re.compile(r"(?:!+|<\s*/?\s*[A-Za-z]{0,10}|\[[\d,\s]{0,40}(?:\](?:\([^\s)]{0,200})?)?)$")
_STATUS = re.compile(r"(?:Answer: )?SAURON_STATUS:[ \t]*(\w*)")
_LONGEST_FIRST_LINE = 400
_LONGEST_CODE = 200


def _split(text: str, undecided: re.Pattern, final: bool) -> tuple[str, str]:
    """What can be used now, and the end that has to wait for more text."""
    found = None if final else undecided.search(text)
    cut = found.start() if found else len(text)
    # A number in brackets stays as it is in code, so code waits for its closing mark.
    line = text.rfind("\n") + 1
    mark = text.rfind("`")
    if not final and mark >= line and text.count("`", line) % 2 and len(text) - mark <= _LONGEST_CODE:
        cut = min(cut, mark)
    return text[:cut], text[cut:]


def safe(text: str) -> str:
    """Text that shows no pictures and opens or closes no page elements."""
    return _TAG.sub("&lt;", re.sub(r"!+(?=\[)", "", text))


class Draft:
    """Feed it the model's text in any pieces. It returns what can be shown so far."""

    def __init__(self):
        self.showed = False
        self._start()

    def _start(self):
        self.buffer, self.unsafe, self.body, self.hidden = "", "", False, False

    def feed(self, text: str | None) -> str:
        """``None`` means the model starts over."""
        if text is None:
            self._start()
            again, self.showed = self.showed, False
            return branded(AGAIN) if again else ""
        self.buffer += text
        return self._ready(final=False)

    def end(self) -> str:
        return self._ready(final=True)

    def _ready(self, final: bool) -> str:
        if not self.body and not self.hidden:
            self._first_line(final)
        if self.hidden or not self.body:
            self.buffer = "" if self.hidden else self.buffer
            return ""
        ready, self.buffer = _split(self.buffer, _MAYBE_SOURCE, final)
        # Leaving a source number out can join the text around it into a picture or
        # a tag, so that is looked for afterwards.
        ready, self.unsafe = _split(self.unsafe + _SOURCES.sub("", ready), _MAYBE_UNSAFE, final)
        # Open WebUI turns [1] into a link to a source. Here it can only be part of the text.
        ready = safe(numbered_citations(ready, []))
        self.showed = self.showed or bool(ready.strip())
        return ready

    def _first_line(self, final: bool) -> None:
        """The first line says whether this is an answer. It is not part of the text."""
        text = self.buffer.lstrip()
        if text.startswith("```"):
            fence, newline, rest = text.partition("\n")
            if fence in ("```", "```json"):
                if not newline:
                    return
                text = rest.lstrip()
        line, newline, rest = text.partition("\n")
        if not newline and not final and len(line) < _LONGEST_FIRST_LINE:
            return
        status = _STATUS.match(line)
        if text.startswith("{") or (status and status[1] != "answer"):
            self.hidden = True
        elif text:
            self.body, self.buffer = True, (line[status.end():] + newline + rest).lstrip() if status else text
