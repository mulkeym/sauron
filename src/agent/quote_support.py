"""Conservative quotation checks and bounded retrieval of original support.

This checks literal attribution, not semantic entailment of paraphrases.
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache

# The passages of an answer are compared with each of its quotations, so their cleaned-up
# text is kept. An answer has up to a few hundred of them.
_remembered = lru_cache(maxsize=1024)


# Signs that only look different: a typographic apostrophe, a hyphen that doesn't break, a minus sign.
_SAME_SIGNS = str.maketrans({"\u2019": "'", "\u2018": "'", "\u2010": "-", "\u2011": "-", "\u2212": "-"})


@_remembered
def normalize_quote(text: str) -> str:
    # PDF extraction may omit spaces or wrap lines. Preserve case, punctuation,
    # negation, numbers and direction; never fuzzy-match a different statement.
    text = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).replace("\u00ad", "").translate(_SAME_SIGNS)
    # Do not merge separate numeric values ("9 0" must not become "90").
    return re.sub(r"(?<!\d) | (?!\d)", "", text)


def primary_text(text: str) -> str:
    # Ingestion prepends generated document summaries to original text chunks.
    # Those summaries cannot establish an exact quotation from the original.
    if text.startswith("Document:") and "\nSummary:" in text.split("\n\n", 1)[0]:
        return text.partition("\n\n")[2]
    return text


def literal_spans(text):
    # Check inline code as literal source content too: invented commands can be
    # dangerous even when the surrounding prose has an otherwise valid citation.
    for match in re.finditer(r'`([^`\n]+)`|["“]([^"”]+)["”]', text):
        yield match[1] or match[2], bool(match[1])


def _cited_ids(text):
    return set(re.findall(r"\[(E[A-Za-z0-9_-]+)\]", text))


def _paragraph_sources(paragraphs):
    """The evidence IDs each paragraph cites. A list without any takes those of the line
    that introduces it: "The diagram shows [E1]:"."""
    sources, introduced = [], set()
    for text in paragraphs:
        ids = _cited_ids(text)
        lines = [line for line in text.splitlines() if line.strip()]
        if lines and all(re.match(r"\s+\S|(?:[-*+•]|\d+[.)])\s", line) for line in lines):
            ids = ids or introduced
        elif lines:
            plain = re.sub(r"\[E[A-Za-z0-9_-]+\]", "", text)
            introduced = ids if plain.rstrip(" \t\r\n*_").endswith(":") else set()
        sources.append(ids)
    return sources


def _change_paragraphs(answer, change):
    """Apply ``change(text, evidence_ids)`` to each paragraph outside fenced code."""
    parts = re.split(r"(```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$))", answer)
    for i in range(0, len(parts), 2):
        pieces = re.split(r"(\n\s*\n)", parts[i])
        pieces[::2] = [change(text, ids) for text, ids in zip(pieces[::2], _paragraph_sources(pieces[::2]))]
        parts[i] = "".join(pieces)
    return "".join(parts)


def edition_note(edition: dict) -> str:
    """What Sauron writes above a passage about its document's edition."""
    if not edition.get("family"):
        return ""
    return (f"document revision {edition.get('revision') or 'unknown'}; "
            f"applicability {edition.get('applicability') or 'not stated'}")


_LIST_ITEM = re.compile(r"[•●▪◦‣*–-]\s|\(?(?:\d{1,2}|[A-Za-z])[.)]\s")


def _without_running_titles(text, repeated):
    """The text as it reads on over a page break, without the page number and the titles
    at the edge of the pages. Only lines that the document repeats elsewhere are left out."""
    pages = text.split("\n\n")
    for i in range(len(pages) - 1):
        before, after = pages[i].split("\n"), pages[i + 1].split("\n")
        titles = []
        for lines, edge in ((before, -1), (after, 0)):
            while lines and len(titles) < 6 and (lines[edge].strip().isdigit() or lines[edge].strip() in repeated):
                titles.append(lines.pop(edge).strip())
        if any(title.isdigit() for title in titles):
            pages[i], pages[i + 1] = "\n".join(before), "\n".join(after)
    return "\n".join(pages)


def passage_runs(citations):
    """The original text that up to three passages in a row have together: a list of their
    evidence IDs, document ID, text and that text as ``normalize_quote`` returns it.

    Documents are cut into passages by length, so a sentence can start in one and end in
    the next. Each repeats the end of the one before it. Pictures have no such text.
    """
    placed = {(c.doc_id, c.chunk_size_tier, c.chunk_index): (c.evidence_id, primary_text(c.snippet))
              for c in citations if c.source_kind == "document" and not c.figure_id
              and c.chunk_size_tier not in ("", "summary", "table_row")}
    joined = []
    for (doc_id, tier, index), (eid, text) in placed.items():
        ids = [eid]
        joined.append((ids, doc_id, text))
        for step in (1, 2):
            if (doc_id, tier, index + step) not in placed:
                break
            eid, more = placed[doc_id, tier, index + step]
            shared = next((n for n in range(min(len(text), len(more), 1000), 9, -1) if text.endswith(more[:n])), 0)
            text += more[shared:] if shared else "\n\n" + more  # cut between two paragraphs or pages
            ids = [*ids, eid]
            joined.append((ids, doc_id, text))
    # A line that follows two different ones stands in two places, whatever passages it is in.
    # The first line of a passage can be the end of one, so it tells nothing. Sentences and
    # list items are no titles.
    before = {}
    for _, doc_id, text in joined:
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        for previous, line in zip(lines[1:], lines[2:]):
            if line[-1] not in ".,:;!?" and not _LIST_ITEM.match(line):
                before.setdefault(doc_id, {}).setdefault(line, set()).add(previous)
    repeated = {doc_id: {line for line, previous in lines.items() if len(previous) > 1} for doc_id, lines in before.items()}
    runs = []
    for ids, doc_id, text in joined:
        for reading in dict.fromkeys((text, _without_running_titles(text, repeated.get(doc_id, ())))):
            runs.append((ids, doc_id, reading, normalize_quote(reading)))
    return sorted(runs, key=lambda run: len(run[0]))


def unsupported_quotes(answer, citations, question="", documents=None, filenames=(), runs=None):
    """Quotations not found in the original they cite. ``documents`` holds, by
    evidence ID, the original passages that a cited set of notes was taken from.
    ``filenames`` are the files the model was given passages from. A quotation can run
    over several passages in a row if all of them are cited. ``runs`` are the
    ``passage_runs`` of all passages the model was given, else of the cited ones."""
    # Mermaid strings are generated drawing syntax, not asserted verbatim quotes.
    # Other code (especially commands) remains subject to literal validation.
    answer = re.sub(r"(?m)^\s*(`{3,}|~{3,})mermaid[^\n]*\n[\s\S]*?^\s*\1\s*$", "", answer)
    by_id = {c.evidence_id: c for c in citations}
    normalized = {eid: normalize_quote(primary_text(c.snippet)) for eid, c in by_id.items()
                  if c.source_kind in {"document", "query_result"}}
    normalized.update({eid: "\n".join(normalize_quote(primary_text(text)) for text in texts)
                       for eid, texts in (documents or {}).items()})
    pictures = {c.figure_id for c in citations if c.figure_id}
    failures = []
    paragraphs = re.split(r"\n\s*\n", answer)
    for paragraph, ids in zip(paragraphs, _paragraph_sources(paragraphs)):
        for quote, is_code in literal_spans(paragraph):
            needle = normalize_quote(quote if is_code else re.sub(r"\n[ \t]*>", "\n", quote))  # a quotation in a Markdown quote
            # Quoting a term from the user's question is not a source quotation.
            if not needle or (not is_code and needle.rstrip(".,;:!?") in normalize_quote(question)):
                continue
            # Names of files and pictures are cited metadata, often formatted as inline code.
            if quote in pictures or quote in filenames or any(quote == by_id[eid].filename for eid in ids if eid in by_id):
                continue
            if any(needle in normalized.get(eid, "") for eid in ids):
                continue
            if runs is None:
                runs = passage_runs(citations)
            if not any(ids.issuperset(run) and needle in text for run, _, _, text in runs):
                failures.append({"quote": quote, "evidence_ids": sorted(ids)})
    return failures


@_remembered
def _wording(text: str) -> str:
    """Only the words, numbers and signs of a text: no capitals, spaces or ordinary
    punctuation. Whatever separates two numbers stays, and so does a minus sign."""
    text = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).replace("\u00ad", "").casefold()
    ordinary = r"[\s.,:;?'\"‘’“”()\[\]{}*_#|•·/\\]+"
    return re.sub(rf"(?<!\d){ordinary}|{ordinary}(?!\d)|[-–—](?!\d)", "", text)


def _has_wording(text: str, words: str) -> bool:
    # A number must be the whole number, with its sign or comparison.
    start = r"(?<![\d.,<>≤≥~+–-])" if words[0].isdigit() else ""
    end = r"(?![\d%]|[.,]\d)" if words[-1].isdigit() else ""
    return re.search(start + re.escape(words) + end, text) is not None


def _is_label(quote: str) -> bool:
    # Some PDFs have no spaces between words, so a whole sentence can look like one word.
    return len(quote.split()) <= 3 and len(quote) < 40


def drop_quotation_marks(answer, citations, supplied, question="", documents=None, runs=None):
    """Turn wording that isn't an exact quotation, but is the sources' own, into prose.

    Models put quotation marks around headings, labels and lightly edited phrases.
    Without the marks such a phrase claims no more than the cited prose around it.
    It must have the same words, numbers and order as a passage its paragraph cites,
    the summary of a document it cites, a name, heading or page of any supplied source, or
    the question. A label of up to three words may come from any supplied passage. Notes
    and descriptions written by a model don't count.
    Everything else keeps its marks, so ``unsupported_quotes`` still rejects it. Code is
    never changed.
    """
    passages = {c.evidence_id: [_wording(primary_text(c.snippet))] for c in supplied
                if c.source_kind in {"document", "query_result"}}
    for eid, texts in (documents or {}).items():
        passages.setdefault(eid, []).extend(_wording(primary_text(text)) for text in texts)
    # Models see the summary above a passage. It's never an exact quotation of the document.
    whole = {c.evidence_id: _wording(c.snippet) for c in supplied if c.source_kind == "document"}
    names = [_wording(name) for c in supplied for name in (c.filename, c.section_title, c.caption) if name]
    names += [f"page{page}" for page in {n for c in supplied for n in (c.page, c.page_end) if n is not None}]
    names.append(_wording(question))

    def paragraph(text, ids):
        refs = "".join(f"[{eid}]" for eid in ids)

        def replace(match):
            quote = match[1]
            if quote is None or not unsupported_quotes(match[0] + refs, citations, question, documents, runs=runs):
                return match[0]
            words = _wording(quote)
            allowed = names + [whole[eid] for eid in ids if eid in whole] + [
                text for eid, texts in passages.items() for text in texts if eid in ids or _is_label(quote)]
            return quote if words and any(_has_wording(text, words) for text in allowed) else match[0]
        return re.sub(r'`[^`\n]+`|["“]([^"”]+)["”]', replace, text)

    return _change_paragraphs(answer, paragraph)


def unquote_edition_notes(answer, supplied):
    """Take the quotation marks off Sauron's own notes about the edition of a cited source.

    Models quote them as if the document said so. They are Sauron's words, so they are
    neither a wrong quotation nor the quotation from a document that a procedure needs.
    """
    def words(text):
        return re.findall(r"\w+(?:[.-]\w+)*", unicodedata.normalize("NFKC", text).casefold())
    notes = {c.evidence_id: words(edition_note(c.edition)) for c in supplied}

    def paragraph(text, ids):
        def replace(match):
            quote = words(match[1] or "")
            ours = {"revision", "applicability"} & set(quote) and any(
                note[i:i + len(quote)] == quote for note in (notes.get(eid, []) for eid in ids) for i in range(len(note)))
            return match[1] if ours else match[0]
        return re.sub(r'`[^`\n]+`|["“]([^"”]+)["”]', replace, text)
    return _change_paragraphs(answer, paragraph)


def credit_quotations(answer, supplied, question="", documents=None, runs=None):
    """Add the right citation to a quotation credited to another passage of its document.

    Models read many neighbouring passages and sometimes name the wrong one, or none. The
    words must be whole and exact, and a short value such as "60 seconds" is left out, so
    it can't borrow a passage about something else. Only passages the model was given count,
    from a document its paragraph cites, or the answer when the paragraph cites nothing.
    Its own citations stay, and so does all that no passage contains. One that runs over
    several passages in a row gets all of them. A command gets a citation only if it is long
    enough to be told from a label and its paragraph cites nothing.
    """
    by_id = {c.evidence_id: c for c in supplied}
    runs = passage_runs(supplied) if runs is None else runs
    everywhere = _cited_ids(answer)

    def paragraph(text, ids):
        refs = "".join(f"[{eid}]" for eid in ids)
        cited = [by_id[eid] for eid in sorted(ids or everywhere) if eid in by_id]

        def distance(passage):
            pages = [abs(passage.page - c.page) for c in cited
                     if c.doc_id == passage.doc_id and None not in (passage.page, c.page)]
            return min(pages, default=float("inf"))

        def replace(match):
            quote, is_code = match[1] or match[0][1:-1], match[1] is None
            if ((is_code and (ids or _is_label(quote))) or (_is_label(quote) and re.search(r"\d", quote))
                    or not unsupported_quotes(match[0] + refs, supplied, question, documents, runs=runs)):
                return match[0]
            # The comma or full stop before the closing mark is often the answer's own.
            for exact in dict.fromkeys((quote,) if is_code else (quote, quote.rstrip(".,"))):
                words = r"(?<!\w)" + r"\s*".join(map(re.escape, exact.split())) + r"(?!\w)"
                sources = [c for c in supplied if c.source_kind == "document" and c.doc_id in {x.doc_id for x in cited}
                           and normalize_quote(exact) in normalize_quote(primary_text(c.snippet))
                           and re.search(words, primary_text(c.snippet))]
                if sources:
                    source = min(sources, key=distance).evidence_id
                    return f"{match[0][0]}{exact}{match[0][-1]} [{source}]{quote[len(exact):]}"
                needle = normalize_quote(exact)
                found = [run for run, doc_id, text, plain in runs if doc_id in {x.doc_id for x in cited}
                         and needle in plain and re.search(words, text)]
                if found:
                    best = min(found, key=lambda run: (len(run), len(set(run) - ids), min(distance(by_id[eid]) for eid in run)))
                    added = " ".join(f"[{eid}]" for eid in best if eid not in ids)
                    return f"{match[0][0]}{exact}{match[0][-1]} {added}{quote[len(exact):]}"
            return match[0]
        return re.sub(r'`[^`\n]+`|["“]([^"”]+)["”]', replace, text)
    return _change_paragraphs(answer, paragraph)


# Words that a quotation may add to the document's own without saying anything else.
_FILLERS = set("a an the of to and that which this these is are then also please your".split())
# Words that lead into a quotation. They belong in front of it.
_LEADS = _FILLERS | set("with by from in on at for as it has have be".split())
# Words that decide what a sentence says. They may be missing from neither side.
_DECIDING = re.compile(r"no|not|never|none|nor|neither|without|cannot|\w+n['’]t|only|unless|except|until|before|after|if|when|optional|may|can|must|should")
_MOST_LEFT_OUT = 400  # characters, from the end of one part of a quotation to the end of the next
_JOINT = re.compile(r"\s*(?:\[\s*(?:\.{3}|…)\s*\]|\.{3,}|…)[\s.]*")


def _words(text):
    """(word, start, end) of each word, without the punctuation around it. Signs before a number stay."""
    found = []
    for match in re.finditer(r"\S+", text):
        word = re.sub(r"[–—]", "-", unicodedata.normalize("NFKC", match[0]).translate(_SAME_SIGNS)).casefold().strip(".,:;?!'\"‘’“”()[]{}*_#|•·")
        if word:
            found.append((word, match.start(), match.end()))
    return found


@_remembered
def _vocabulary(text):
    return frozenset(word for word, *_ in _words(text))


def _harmless(extra, missing, length):
    """Whether words a quotation adds and lacks are only fillers and other forms of a word."""
    missing = list(missing)
    for word in extra:
        form = next((other for other in missing if other != word and min(len(word), len(other)) > 3 and abs(len(word) - len(other)) <= 2
                     and not re.search(r"\d", word + other) and (word.startswith(other) or other.startswith(word))), None)
        if form:
            missing.remove(form)
        elif word not in _FILLERS:
            return False
    lost = [word for word in missing if word not in _FILLERS]
    return len(lost) <= max(1, length // 8) and not any(_DECIDING.fullmatch(word) or re.search(r"\d", word) for word in lost)


def _closest(written, text):
    """The part of the original that a quotation repeats with harmless changes, or ""."""
    quoted = [word for word, *_ in _words(written)]
    # Without most of its words, no part of the text can repeat the quotation (see below).
    if len(quoted) < 5 or sum(word in _vocabulary(text) for word in quoted) < .8 * len(quoted):
        return ""
    words = _words(text)
    if len(words) < 5:
        return ""
    original = [word for word, *_ in words]
    blocks = [m for m in SequenceMatcher(None, original, quoted, autojunk=False).get_matching_blocks() if m.size]
    if not blocks:
        return ""
    longest = max(blocks, key=lambda m: m.size)
    near = [m for m in blocks if abs((m.a - m.b) - (longest.a - longest.b)) <= 3 + len(quoted) // 8]
    if sum(m.size for m in near) < .8 * len(quoted):
        return ""
    first, last = near[0].a, near[-1].a + near[-1].size
    # A word that was changed at an end isn't between two that match.
    before, after = near[0].b, len(quoted) - near[-1].b - near[-1].size
    for start, end in dict.fromkeys(((first, last), (max(0, first - before), last + after))):
        matched = {i for m in near for i in range(m.a, m.a + m.size)}
        extra = [word for i, word in enumerate(quoted) if not any(m.b <= i < m.b + m.size for m in near)]
        missing = [word for i, word in enumerate(original[start:end], start) if i not in matched]
        if end <= len(words) and _harmless(extra, missing, end - start):
            return " ".join(text[words[start][1]:words[end - 1][2]].split())
    return ""


def _with_omissions(parts, text):
    """The document's words for the parts of one quotation, if they follow each other closely in the text and
    nothing between them decides what it says. A part can be short, because the others show where it stands."""
    parts = [part.strip(" \n\t.,:;") for part in parts]
    if not all(parts) or all(map(_is_label, parts)):
        return None
    words = [r"(?<!\w)" + r"\s+".join(map(re.escape, part.split())) + r"(?!\w)" for part in parts]
    for start in re.finditer(words[0], text):
        found = [start]
        for word in words[1:]:
            following = re.compile(word).search(text, found[-1].end(), found[-1].end() + _MOST_LEFT_OUT)
            if not following or any(_DECIDING.fullmatch(w) for w, *_ in _words(text[found[-1].end():following.start()])):
                break
            found.append(following)
        else:
            return [" ".join(match[0].split()) for match in found]
    return None


def correct_quotations(answer, supplied, question="", documents=None, runs=None):
    """Put the document's own words back into a quotation that differs from them harmlessly.

    Models join two sentences with "…", add a full stop or drop an article. A quotation has
    to be exact, so it gets the original words, each joined part its own marks, and the
    citation of its passage. Another number, a "not", a "must" for a "can" and any word that
    the document doesn't use are no harmless changes. Nor is a change in code. Only
    passages the model was given count, from a document its paragraph or answer cites.
    """
    runs = passage_runs(supplied) if runs is None else runs
    by_id = {c.evidence_id: c for c in supplied}
    singles = [([c.evidence_id], c.doc_id, primary_text(c.snippet)) for c in supplied if c.source_kind == "document" and not c.figure_id]
    passages = [(*single, normalize_quote(single[2])) for single in singles] + [run for run in runs if len(run[0]) > 1]
    everywhere = _cited_ids(answer)

    def paragraph(text, ids):
        refs = "".join(f"[{eid}]" for eid in ids)
        cited = {by_id[eid].doc_id for eid in ids or everywhere if eid in by_id}
        candidates = sorted((run for run in passages if run[1] in cited), key=lambda run: (len(set(run[0]) - ids), len(run[0])))

        def original(part):
            """(words that lead into it, the words of the document, its passages)"""
            for exact in (part, part.rstrip(".,")):
                words = r"(?<!\w)" + r"\s*".join(map(re.escape, exact.split())) + r"(?!\w)"
                for run, _, whole, plain in candidates:
                    if not _is_label(exact) and normalize_quote(exact) in plain and re.search(words, whole):
                        return "", exact, run
            lead, rest = "", part
            while True:
                for run, _, whole, _ in candidates:
                    exact = _closest(rest, whole)
                    if exact and not re.search(r'["“”`|]|\[E', exact):
                        return lead, exact, run
                word, _, rest = rest.lstrip().partition(" ")
                if word.casefold() not in _LEADS or len(lead.split()) == 2:
                    return None
                lead += word + " "

        def replace(match):
            quote = match[1]
            if quote is None or not unsupported_quotes(match[0] + refs, supplied, question, documents, runs=runs):
                return match[0]
            quote = re.sub(r"\n[ \t]*>", "\n", quote)
            whole = original(quote)  # The document can have an ellipsis itself.
            if whole and normalize_quote(whole[1]) == normalize_quote(quote.rstrip(".,")):
                return match[0]  # It only lacks its citation, see credit_quotations.
            written = [part for part in _JOINT.split(quote) if part.strip()]
            parts = [whole] if whole else [original(part) for part in written]
            if len(parts) > 1 and None in parts:
                parts = next(([("", exact, run) for exact in found] for run, _, text, _ in candidates
                              if (found := _with_omissions(written, text))), parts)
            if not parts or None in parts:
                return match[0]
            added = "".join(f" [{eid}]" for eid in dict.fromkeys(eid for *_, run in parts for eid in run) if eid not in ids)
            fixed = " … ".join(f"{lead}{match[0][0]}{exact}{match[0][-1]}" for lead, exact, _ in parts) + added
            return match[0] if unsupported_quotes(fixed + refs, supplied, question, documents, runs=runs) else fixed
        return re.sub(r'`[^`\n]+`|["“]([^"”]+)["”]', replace, text)
    return _change_paragraphs(answer, paragraph)


QUOTE_LEFT_OUT = "*(quotation left out: not found word for word in the cited passages)*"
COMMAND_LEFT_OUT = "*(command left out: not found word for word in the cited passages)*"


def leave_out(answer, citations, question="", documents=None, filenames=(), runs=None):
    """The answer with a visible note in place of each quotation and command that fails, how many
    there were, and how many hold."""
    count = {True: 0, False: 0}

    def paragraph(text, ids):
        refs = "".join(f"[{eid}]" for eid in ids)

        def replace(match):
            fails = bool(unsupported_quotes(match[0] + refs, citations, question, documents, filenames, runs))
            count[fails] += 1
            return match[0] if not fails else QUOTE_LEFT_OUT if match[0][0] != "`" else COMMAND_LEFT_OUT
        return re.sub(r'`[^`\n]+`|["“][^"”]+["”]', replace, text)
    shown = _change_paragraphs(answer, paragraph)
    return shown, count[True], count[False]


def has_source_quote(answer, question="", citations=None, filenames=()):
    # Inline code is a literal quotation too, provided it matches an original
    # passage cited in its own paragraph. A filename metadata match alone does
    # not qualify. Fenced generated code (including Mermaid) never counts.
    answer = re.sub(r"(?m)^\s*(`{3,}|~{3,})[^\n]*\n[\s\S]*?^\s*\1\s*$", "", answer)
    by_id = {c.evidence_id: c for c in citations or [] if c.source_kind in {'document', 'query_result'}}
    for paragraph in re.split(r"\n\s*\n", answer):
        refs = re.findall(r'\[(E[A-Za-z0-9_-]+)\]', paragraph)
        for text, is_code in literal_spans(paragraph):
            needle = normalize_quote(text)
            if not needle or (not is_code and needle in normalize_quote(question)):
                continue
            if not is_code and text in filenames:
                continue
            if not is_code:
                return True  # Attribution is checked separately by unsupported_quotes.
            if any(ref in by_id and text not in (by_id[ref].filename, by_id[ref].figure_id)
                   and needle in normalize_quote(primary_text(by_id[ref].snippet)) for ref in refs):
                return True
    return False


def about_directions(state):
    return bool(re.search(r"\b(?:directions?|upstream|downstream|arrows?)\b|\btwo\s+lines\b", state.get("question", ""), re.I))


def needs_quoted_support(state):
    # General troubleshooting can be a cited paraphrase. Literal quotations and
    # commands are still checked independently, whether or not one is required.
    return (state.get("technical_intent") in {"procedure", "command_reference"}
            or (state.get("technical_intent") == "troubleshooting"
                and bool(re.search(r"\b(?:commands?|syntax|procedure|step[- ]by[- ]step)\b", state.get("question", ""), re.I)))
            or about_directions(state))


def _excerpted_files(pack, refs, needles):
    """The files whose excerpts in a cited knowledge graph contain these quotations, most first."""
    found = {}
    for c in pack.citations:
        if c.evidence_id in refs and c.doc_id == "knowledge-graph":
            _, *excerpts = re.split(r"(?m)^Source excerpt \[(.*?)\]: ", c.snippet)
            for name, text in zip(excerpts[::2], excerpts[1::2]):
                text = normalize_quote(text)
                found.setdefault(name, set()).update(n for n in needles if n in text)
    return sorted((name for name in found if found[name]), key=lambda name: -len(found[name]))


def retrieve_quote_support(state, pack, failures):
    """Search at most two already cited, authorized documents (256 rows each). For a
    quotation from the knowledge graph that is the document its excerpt is from.

    Exact quote matches plus up to six reranked primary spans are new evidence
    for regeneration. Never substitute a citation into the old answer.
    """
    import asyncio
    from src.api.routes_ingest import get_metadata_store, get_vector_store
    from src.agent.state import chunk_key

    from src.retrieval.query_scope import in_datasets
    groups = state.get("user_groups", [])
    allowed = set(state.get("allowed_doc_ids") or [])
    if not groups or not allowed:
        return None
    refs = {eid for f in failures for eid in f["evidence_ids"]}
    needles = [normalize_quote(f["quote"]) for f in failures[:8] if f["quote"]]
    doc_ids = [c.doc_id for c in pack.citations if c.evidence_id in refs and c.doc_id in allowed]
    files = _excerpted_files(pack, refs, needles)
    store = get_metadata_store()

    async def authorized():
        result = []
        if files:
            usable = [d for d in await store.list_documents(groups) if d.doc_id in allowed]
            doc_ids.extend(d.doc_id for name in files for d in usable if d.filename == name)
        for doc_id in list(dict.fromkeys(doc_ids))[:2]:
            doc = await store.get_document(doc_id)
            revision = state.get("edition_decisions", {}).get(doc_id, {}).get("source_revision")
            if (doc is not None and revision and doc.content_hash == revision
                    and ("ALL" in groups or set(doc.acl_groups).intersection(groups))
                    and in_datasets(doc, state.get("dataset_ids"))):
                result.append(doc_id)
        return result

    doc_ids = asyncio.run(authorized())
    vs = get_vector_store()
    candidates = []
    for doc_id in doc_ids:
        chunks, _ = vs.read_document_page(doc_id, groups, limit=256)
        candidates.extend(c for c in chunks if c.metadata.content_type == "text"
                          and c.metadata.chunk_size_tier == "medium")
    if not candidates:
        return None
    exact = [c for c in candidates if any(n in normalize_quote(primary_text(c.text)) for n in needles)]
    if needles and not exact:
        return None
    # Reuse the existing reranker to recover nearby subject matter as well as
    # the quoted sentence (e.g. upstream/downstream versus a flow-path table).
    vs.rerank_chunks(candidates, state["question"], top_n=len(candidates))
    selected = exact[:8] + sorted(candidates, key=lambda c: -c.score)[:6]
    existing = {chunk_key(c): c for c in state.get("retrieved_chunks", [])}
    priority = max((c.score for c in existing.values()), default=0) + 1
    for c in selected:
        existing[chunk_key(c)] = c.model_copy(update={"score": priority})
    return {**state, "retrieved_chunks": list(existing.values())}


def plain_hyphens_in_code(answer):
    """Commands are copied. Models write some with a hyphen that no program understands."""
    return re.sub(r"```[\s\S]*?(?:```|$)|`[^`\n]+`", lambda code: re.sub("[\u2010\u2011]", "-", code[0]), answer)


def repair_quotation_punctuation(answer, citations):
    """Move a stylistic trailing comma outside an otherwise exact quotation.

    No fuzzy matching: words, case, numbers, commands and internal punctuation
    are unchanged. Only a non-code quote ending in a letter plus comma qualifies.
    """
    from src.citations import map_prose
    originals = {c.evidence_id: normalize_quote(primary_text(c.snippet)) for c in citations
                 if c.source_kind in {'document', 'query_result'}}
    def paragraph(text):
        refs = re.findall(r'\[(E[A-Za-z0-9_-]+)\]', text)
        def replace(match):
            quoted = match[2]
            exact = normalize_quote(quoted)
            base = normalize_quote(quoted[:-1])
            if (len(quoted) > 1 and quoted[-2].isalpha()
                    and not any(exact in originals.get(ref, '') for ref in refs)
                    and any(base in originals.get(ref, '') for ref in refs)):
                return match[1] + quoted[:-1] + match[3] + ','
            return match[0]
        return map_prose(text, lambda prose: re.sub(r'(["“])([^"”\n]+,)(["”])', replace, prose))
    # Retain paragraph boundaries; quotations must match their own citation.
    return map_prose(answer, lambda prose: ''.join(part if i % 2 else paragraph(part)
                   for i, part in enumerate(re.split(r'(\n\s*\n)', prose))))
