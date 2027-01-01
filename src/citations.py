"""Human-readable citation presentation; canonical evidence IDs stay in stored data."""
from __future__ import annotations

from html import escape
import re
from urllib.parse import quote, urlsplit, urlunsplit


def _record(citation):
    return citation.model_dump() if hasattr(citation, "model_dump") else citation


def page_label(page, page_end=None) -> str:
    """"page 4", or "pages 4–5" for a passage that runs over a page break."""
    if page is None:
        return ""
    return f"pages {page}–{page_end}" if page_end is not None and page_end > page else f"page {page}"


CATALOG_ENTRY = "catalog entry"


def citation_place(citation) -> str:
    """Where in its file a source is, in words."""
    c, parts = _record(citation), []
    if c.get("page") is not None:
        parts.append(page_label(c["page"], c.get("page_end")))
    if c.get("slide") is not None:
        parts.append(f"slide {c['slide']}")
    section = " ".join(str(c.get("section_title") or "").split())
    if section:
        parts.append(section[:120] + ("…" if len(section) > 120 else ""))
    if c.get("figure_id"):
        parts.append("diagram")
    kind = c.get("source_kind", "document")
    if kind == "query_result":
        parts.append("query result")
    elif kind == "derived":
        parts.append("derived summary")
    elif kind == "catalog":
        parts.append(CATALOG_ENTRY)
    elif not parts and c.get("chunk_index") is not None:
        parts.append(f"passage {int(c['chunk_index']) + 1}")
    revision = c.get("edition", {}).get("revision")
    if revision:
        parts.append(f"revision {revision}")
    return ", ".join(parts)


def citation_file(citation) -> str:
    return " ".join(str(_record(citation).get("filename") or "Source").split())


def citation_label(citation) -> str:
    place = citation_place(citation)
    return citation_file(citation) + (f" — {place}" if place else "")


def citation_details(citation) -> dict:
    """Keep machine provenance alongside a ready-to-display label for clients."""
    return {**_record(citation), "display_label": citation_label(citation)}


def citation_url(citation) -> str:
    """Use an existing source URL only; never invent public chunk/download routes."""
    c = _record(citation)
    url = c.get("source_url") or ""
    if any(ord(ch) < 32 or ch == "\\" for ch in url):
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
            return ""
        if parsed.path.lower().endswith('.pdf') and c.get('page') is not None and not parsed.fragment:
            parsed = parsed._replace(fragment=f"page={c['page']}")
        return quote(urlunsplit(parsed), safe=":/?#@!$&'*+,;=%-._~")
    except ValueError:
        return ""


def citation_markdown(citation, *, target=None, label=None) -> str:
    # Metadata is untrusted. Escape labels independently from validated URLs.
    label = re.sub(r"([\\`*_{}\[\]!|])", r"\\\1", escape(label or citation_label(citation), quote=False))
    url = target if target is not None else citation_url(citation)
    return f"[{label}]({url})" if url else f"[{label}]"


# Leave literal code and existing Markdown links untouched. Only exact, supplied
# evidence markers (or legacy ordinal references) may become source labels.
_ID = r"E[A-Za-z0-9_-]+"
_CODE_OR_LINK = r"```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`+[^`]*`+|!?\[[^\]\n]*\]\([^\n]*?\)"
_MARKER = re.compile(
    rf"(?P<literal>{_CODE_OR_LINK}|"
    # [text][label] is a link, but [E1][E2] and [3][E1] are citations beside other brackets.
    rf"(?!\[{_ID}\])\[[^\]\n]*\]\[(?!{_ID}\])[^\]\n]*\])"
    rf"|(?<!\\)\[(?P<id>{_ID}|\d+)\]"
)
# Everything Open WebUI would show as a source link: [1], [1, 2] and [1#note].
_NUMBER = r"\d+(?:#[^,\]\s]+)?"
_NUMBERED = re.compile(
    rf"(?P<literal>{_CODE_OR_LINK})"
    rf"|(?<!\\)\[(?:(?P<id>{_ID})|(?P<numbers>{_NUMBER}(?:,\s*{_NUMBER})*))\]"
)


def render_citations(answer, citations, *, local_links=False, aliases=None):
    """Format at delivery time, after validation, including canonical cached answers."""
    if not answer:
        return answer
    labels = {}
    for ordinal, citation in enumerate(citations, 1):
        c = _record(citation)
        key = c.get("evidence_id") or str(ordinal)
        label = citation_markdown(c, target=f"#citation-{ordinal}" if local_links else None,
                                  # A list of files already names each one right before its source.
                                  label=CATALOG_ENTRY if c.get("source_kind") == "catalog" else None)
        labels[key] = label
    if aliases:
        labels.update({alias: labels[eid] for alias, eid in aliases.items() if eid in labels})
    return _MARKER.sub(lambda m: m[0] if m.group('literal') else labels.get(m['id'], m[0]), answer)


def _numbers(citations) -> dict:
    numbers = {}
    for ordinal, citation in enumerate(citations, 1):
        numbers.setdefault(_record(citation).get("evidence_id") or str(ordinal), ordinal)
    return numbers


def linked_numbers(answer, citations):
    """Replace evidence markers with [1](#source-1), [2](#source-2)… in the order the citations are listed."""
    numbers = _numbers(citations)
    return _MARKER.sub(lambda m: f"[{numbers[m['id']]}](#source-{numbers[m['id']]})" if m['id'] in numbers else m[0], answer)


def numbered_citations(answer, citations):
    """Replace evidence markers with [1], [2]… in the order the citations are listed.

    A client that turns any [n] into a source link must not do so for brackets
    that belong to the text, such as an interface number, so those are escaped.
    """
    numbers = _numbers(citations)

    def replace(match):
        number = numbers.get(match['id'] or match['numbers'])
        if number:
            return f"[{number}]"
        # Escape the last bracket only: Open WebUI looks for mathematics at every \[
        # and breaks the line there.
        return match[0][:-1] + "\\]" if match['numbers'] else match[0]
    return _NUMBERED.sub(replace, answer)


class CitationStream:
    """Buffer Markdown lines so partial IDs and literal code render consistently."""
    def __init__(self, citations, *, aliases=None):
        self.citations = citations
        self.aliases = aliases
        self.buffer = ""
        self.fence = None

    def feed(self, text, *, final=False):
        self.buffer += text
        cutoff = len(self.buffer) if final else self.buffer.rfind('\n') + 1
        ready, self.buffer = self.buffer[:cutoff], self.buffer[cutoff:]
        rendered = []
        for line in ready.splitlines(keepends=True):
            marker = re.match(r"^\s*(`{3,}|~{3,})", line)
            if self.fence:
                rendered.append(line)
                if marker and marker[1][0] == self.fence[0] and len(marker[1]) >= len(self.fence):
                    self.fence = None
            elif marker:
                self.fence = marker[1]
                rendered.append(line)
            else:
                rendered.append(render_citations(line, self.citations, aliases=self.aliases))
        return ''.join(rendered)


def map_prose(text, transform, *, code_replacement=None):
    """Transform prose while leaving fenced and inline code byte-for-byte intact."""
    pattern = re.compile(r"(```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`+[^`]*`+)")
    return ''.join((part if code_replacement is None else code_replacement) if i % 2 else transform(part)
                   for i, part in enumerate(pattern.split(text)))
