"""Figure references stay small; permission checks precede each binary read."""
from __future__ import annotations

import asyncio
import logging
import math
import re
from urllib.parse import quote

from src.config import settings
from src.figures.storage import FigureStore

logger = logging.getLogger(__name__)

# A picture scoring this far below the best one has little to do with the question.
_FIT_MARGIN = 0.1
# The title and first labels tell what a picture is about. More words only take longer to compare.
_FIT_CHARS = 600
# A picture that only the cited text describes has to fit the question at least this well, from 0 to 1.
_FIT_DESCRIBED = 0.5
# Shorter lines, such as "Notes:", can be in any description.
_LINE_CHARS = 30


def visual_question(question):
    return bool(re.search(r"\b(diagrams?|topolog(?:y|ies)|venn|flowcharts?|illustrations?|figures?|schematics?|images?|pictures?)\b", question, re.I))


def diagram_discovery_question(question):
    """Recognize requests to browse existing figures, not to interpret their content."""
    q = question.strip().lower()
    if not visual_question(q):
        return False
    if re.search(r"\b(explain|compare|contrast|describe|why|differences?|steps?|commands?|configure|troubleshoot|mean|means|represent)\b", q):
        return False
    q = re.sub(r"^(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?", "", q)
    return bool(re.match(r"(?:list|show|find|display|retrieve|locate|search for)\b", q)
                or re.match(
                    r"(?:do (?:you|we|i) have|have (?:you|we|i) got|"
                    r"(?:are|is) there|(?:are|is) (?:any |the )?(?:figures?|diagrams?|images?|pictures?|topolog(?:y|ies))\b.*\bavailable|"
                    r"(?:what|which) (?:diagrams?|figures?|images?|pictures?|topolog(?:y|ies))|"
                    r"(?:what|which) .+? (?:diagrams?|figures?|images?|pictures?) (?:are|do)|"
                    r"(?:do|does) .+? (?:contain|include|have) (?:any )?(?:figures?|diagrams?|images?|pictures?))\b", q))


def every_diagram_question(question):
    """Whether a request to browse figures names no subject, so that it means all of them."""
    q = re.sub(r"[?.!\s]+$", "", question.strip().lower())
    q = re.sub(r"^(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?", "", q)
    return bool(re.fullmatch(
        r"(?:(?:list|show|display|find)(?:\s+me)?|what|which|(?:do|have) (?:you|we|i) (?:have|got)|are there)\s+"
        r"(?:(?:all|every|any|the|of|a|list|available|stored|your|our|my)\s+)*(?:figures|diagrams|images|pictures|drawings)"
        r"(?:\s+(?:that|which|are|do|there|available|stored|(?:you|we|i) have|"
        r"(?:in|from) (?:(?:all|the|your|our|my|these) )*(?:files|documents|docs)))*", q))


async def every_figure_chunks(groups, metadata_store, doc_ids):
    """All stored figures of these documents, by file and page. A search finds the best ones only."""
    from src.retrieval.models import ChunkMetadata, RetrievedChunk
    docs = {d.doc_id: d for d in await metadata_store.list_documents(groups) if d.doc_id in set(doc_ids)}
    found = []
    for figure in await metadata_store.list_figures(list(docs)):
        doc = docs[figure["doc_id"]]
        try:
            if not reference(doc, figure):
                continue
        except (ValueError, OSError):
            continue
        page, slide, caption = figure.get("page"), figure.get("slide"), figure.get("caption") or ""
        found.append(((doc.filename.lower(), doc.doc_id, page or 0, slide or 0, figure["figure_id"]), RetrievedChunk(
            text=f"Figure: {figure['figure_id']}\nCaption: {caption}", score=1.0, metadata=ChunkMetadata(
                doc_id=doc.doc_id, filename=doc.filename, doc_type=doc.doc_type, chunk_index=0, start_char=0,
                acl_groups=doc.acl_groups, content_type="figure", figure_id=figure["figure_id"], caption=caption,
                page=page + 1 if page is not None else None, slide=slide + 1 if slide is not None else None))))
    return [chunk for _, chunk in sorted(found, key=lambda pair: pair[0])]


def image_policy(question, profile=None, query_type=None):
    """How many pictures an answer may show. A question about the files themselves gets none unless it asks."""
    if str(query_type or "") == "metadata" and not visual_question(question):
        return 0
    config = (profile or {}).get("config", {})
    mode = config.get("images", "inherit")
    mode = settings.answer_images if mode == "inherit" else mode
    count = min(settings.answer_max_images, config.get("max_images", settings.answer_max_images))
    return count if mode == "auto" or (mode == "requested" and visual_question(question)) else 0


async def authorized_figure(doc_id, figure_id, groups, metadata_store, admin=False):
    """``admin`` is for the admin pages, which also show datasets that are off."""
    doc = await metadata_store.get_document(doc_id)
    if doc is None or not groups or ("ALL" not in groups and not set(groups).intersection(doc.acl_groups)):
        raise FileNotFoundError("Figure not found")
    if not admin and doc.dataset_id in await metadata_store.off_dataset_ids():
        raise FileNotFoundError("Figure not found")
    figure = await metadata_store.get_figure(doc_id, figure_id)
    if not figure:
        raise FileNotFoundError("Figure not found")
    return doc, figure


def reference(doc, figure, relevance=None, variant=None):
    assets = figure.get("assets", {})
    variant = variant or ("preview" if "preview" in assets else "full")
    asset = assets.get(variant)
    if not asset:
        return None
    path = FigureStore().asset_path(doc.doc_id, asset["key"])
    if not path.is_file() or path.stat().st_size != asset["bytes"]:
        return None
    url = f"/api/v1/documents/{quote(doc.doc_id, safe='')}/figures/{quote(figure['figure_id'], safe='')}/content"
    return {"doc_id": doc.doc_id, "figure_id": figure["figure_id"], "filename": doc.filename,
            "kind": figure.get("kind", "other"), "caption": figure.get("caption", ""),
            "source_text": figure.get("source_text", ""),
            "ocr_text": figure.get("ocr_text", ""), "vision_description": figure.get("vision_description", ""),
            "description": figure.get("description", ""), "source_url": doc.source_url or "",
            "page": figure["page"] + 1 if figure.get("page") is not None else None,
            "slide": figure["slide"] + 1 if figure.get("slide") is not None else None,
            "render_warnings": figure.get("render_warnings", []), "source_page_id": figure.get("source_page_id", ""),
            "source_revision": getattr(doc, "content_hash", "") or "",
            "source": figure.get("source", ""), "analysis_status": figure.get("analysis_status", "complete"),
            "width": asset["width"], "height": asset["height"], "bytes": asset["bytes"],
            "mime_type": "image/png", "sha256": asset["sha256"], "variant": variant,
            "content_url": url + "?variant=" + variant, "available": True,
            "variants": list(assets), "relevance": relevance}


async def image_bytes(doc_id, figure_id, groups, metadata_store, variant="preview", admin=False):
    if variant not in ("preview", "full"):
        raise ValueError("variant must be preview or full")
    doc, figure = await authorized_figure(doc_id, figure_id, groups, metadata_store, admin)
    asset = figure.get("assets", {}).get(variant)
    if not asset:
        raise FileNotFoundError("Figure variant not found")
    store = FigureStore()
    path = store.asset_path(doc_id, asset["key"])
    def read():
        store.validate_file(path, asset["sha256"], asset["bytes"], serving=True)
        return path.read_bytes()
    raw = await asyncio.to_thread(read)
    return raw, reference(doc, figure, variant=variant)


async def search_chunks(query, groups, vector_store, metadata_store, top_k=5, doc_id=None, kind=None, allowed_doc_ids=None, dataset_ids=None):
    from src.retrieval.query_scope import resolve_query_scope
    from src.ingestion.embedder import embed_query
    if not 1 <= top_k <= 20:
        raise ValueError("top_k must be between 1 and 20")
    scope = await resolve_query_scope(groups, metadata_store, dataset_ids=dataset_ids, allowed_doc_ids=allowed_doc_ids, question=query)
    ids = [d for d in scope.doc_ids if not doc_id or d == doc_id]
    if not ids:
        return []
    records = await metadata_store.list_figures(ids)
    if not records:
        return []
    keys = {(r["doc_id"], r["figure_id"]) for r in records}
    vector = await asyncio.to_thread(embed_query, query)
    chunks = await asyncio.to_thread(vector_store.search_figures, vector, query, groups, ids, top_k, kind, authorized_doc_ids=ids)
    return [c for c in chunks if (c.metadata.doc_id, c.metadata.figure_id) in keys]


def _own_words(ref):
    """What tells a picture apart. Its passages in the index also repeat the details of its file."""
    return "\n".join(filter(None, (ref["caption"], ref["source_text"] or ref["description"])))[:_FIT_CHARS]


async def compare(question, refs, vector_store=None):
    """How well each picture fits the question, from 0 to 1, or None without the reranker."""
    if not settings.rerank_final_enabled:
        return None
    try:
        if vector_store is None:
            from src.api.routes_ingest import get_vector_store
            vector_store = get_vector_store()
        return await asyncio.to_thread(vector_store.fit, question, [f"{r['filename']}\n{_own_words(r)}" for r in refs])
    except Exception as e:
        logger.warning(f"Could not compare the found pictures by their own words: {e}")
        return None


async def best_first(question, found, vector_store):
    """The passages of found pictures, given with their references, in the order the pictures fit the question."""
    fits = await compare(question, [ref for _, ref in found], vector_store) if len(found) > 1 else None
    if fits:
        found = [pair for _, pair in sorted(zip(fits, found), key=lambda ranked: -ranked[0])]
    return [chunk for chunk, _ in found]


async def search_diagrams(query, groups, vector_store, metadata_store, top_k=5, doc_id=None, kind=None):
    chunks = await search_chunks(query, groups, vector_store, metadata_store, top_k, doc_id, kind)
    result, seen = [], set()
    for chunk in chunks:
        key = (chunk.metadata.doc_id, chunk.metadata.figure_id)
        if key in seen:
            continue
        seen.add(key)
        try:
            doc, figure = await authorized_figure(*key, groups, metadata_store)
            ref = reference(doc, figure, chunk.score)
        except (FileNotFoundError, ValueError, OSError):
            continue
        if ref:
            result.append(ref)
    return result


def _drawn_pages(citation, figures):
    """The stored pictures of the drawing pages that a cited text passage was taken from.

    A drawing's text and picture show the same page. A PDF page can hold pictures that
    have nothing to do with the text, so there the text has to describe them. A passage
    from three or more pages doesn't tell which one the answer is about.
    """
    first, last = citation.get("page"), citation.get("page_end") or citation.get("page")
    if citation.get("doc_type") != "vsdx" or first is None or last - first > 1:
        return []
    drawn = [f for f in figures
             if f.get("source") == "visio_page_render" and f.get("page") is not None and first <= f["page"] + 1 <= last]
    return [(citation["doc_id"], f["figure_id"]) for f in sorted(drawn, key=lambda f: f["page"])]


def _described(citation, figures):
    """The pictures that a cited text passage describes, in whole or in part.

    A picture's description also stands in the text of its page, where it can be cut into
    several passages. Only the first of those names the picture, so its lines are compared.
    """
    if citation.get("doc_type") == "vsdx":
        return []  # Its text and pictures belong together by page.
    first, last = citation.get("page"), citation.get("page_end") or citation.get("page")
    text = {line.strip() for line in (citation.get("snippet") or "").splitlines() if len(line.strip()) >= _LINE_CHARS}
    return [(citation["doc_id"], f["figure_id"]) for f in figures
            if (first is None or f.get("page") is None or first <= f["page"] + 1 <= last)
            and not text.isdisjoint(line.strip() for line in f.get("description", "").splitlines())]


async def _best_fitting(question, images):
    """The pictures that fit the question, best first.

    An answer can mention pages in passing, so being cited doesn't make a picture useful.
    The vectors in the index can't tell pages of one drawing apart, because each piece
    repeats the same document details, so this compares the pictures' own words.
    """
    if len(images) < 2:
        return images
    from src.ingestion.embedder import embed_query, embed_texts, model_family
    if model_family() != "nomic":  # the margin was measured with its vectors
        fits = await compare(question, images)
        if not fits:
            return images
        ranked = sorted(zip(fits, images), key=lambda pair: -pair[0])
        return [image for fit, image in ranked if fit >= ranked[0][0] / 2]
    words = [_own_words(i) for i in images]
    try:
        asked = await asyncio.to_thread(embed_query, question)
        pictured = await asyncio.to_thread(embed_texts, words)
        fit = [_cosine(asked, vector) for vector in pictured]
    except Exception as e:
        logger.warning(f"Could not compare the cited pictures, keeping the cited order: {e}")
        return images
    ranked = sorted(zip(fit, images), key=lambda pair: -pair[0])
    return [image for score, image in ranked if ranked[0][0] - score <= _FIT_MARGIN]


def _cosine(a, b):
    size = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b, strict=True)) / size if size else 0.0


async def _references(cited, groups, metadata_store):
    """What is needed to show each picture, with the citations that lead to it. Leaves out those not available."""
    found = []
    for key, by in cited.items():
        try:
            doc, figure = await authorized_figure(*key, groups, metadata_store)
            ref = reference(doc, figure, by[0].get("relevance"))
        except (FileNotFoundError, ValueError, OSError):
            continue
        if ref:
            ref["evidence_id"] = by[0].get("evidence_id", "")
            ref["evidence_ids"] = list(dict.fromkeys(c.get("evidence_id", "") for c in by))
            found.append(ref)
    return found


async def answer_images(question, citations, groups, metadata_store, profile=None):
    limit = image_policy(question, profile)
    if not limit:
        return []
    records = [c.model_dump() if hasattr(c, "model_dump") else c for c in citations]
    # The citations that lead to each picture. Pictures cited themselves come first.
    cited, described, stored = {}, {}, {}
    for c in records:
        if c.get("figure_id"):
            cited.setdefault((c["doc_id"], c["figure_id"]), []).append(c)
    for c in records:
        if c.get("figure_id"):
            continue
        if c["doc_id"] not in stored:
            stored[c["doc_id"]] = await metadata_store.list_figures([c["doc_id"]])
        for key in _drawn_pages(c, stored[c["doc_id"]]):
            cited.setdefault(key, []).append(c)
        for key in _described(c, stored[c["doc_id"]]):
            described.setdefault(key, []).append(c)
    if len(cited) > limit and every_diagram_question(question):
        return []  # The answer is a list of all pictures, and each can be opened from there.
    images = await _references(cited, groups, metadata_store)
    # The text may have been cited for something else, so a picture it describes has to fit the question.
    found = await _references({key: by for key, by in described.items() if key not in cited}, groups, metadata_store)
    if found:
        fits = await compare(question, found) or []
        images += [image for fit, image in zip(fits, found) if fit >= _FIT_DESCRIBED]
    if len(images) > 1 and diagram_discovery_question(question):
        # All that the search found is listed, so the pictures shown are only those that fit about as well as the best.
        fits = await compare(question, images)
        if fits:
            ranked = sorted(zip(fits, images), key=lambda pair: -pair[0])
            return [image for fit, image in ranked if fit >= ranked[0][0] / 2][:limit]
    return (await _best_fitting(question, images))[:limit]


async def mcp_result(payload, groups, metadata_store):
    """Deliver inline links when configured, otherwise native image blocks."""
    import base64
    import json
    from fastmcp import FastMCP  # Initialize package before importing tools on older releases.
    from fastmcp.tools import ToolResult
    from mcp.types import TextContent, ImageContent
    payload = dict(payload)
    blocks, delivered, used = [], [], 0
    warnings = list(payload.get("warnings", []))
    from src.figures.presentation import public_images, inline_images, image_markdown
    references = await public_images(payload.get("images", []), groups, metadata_store)
    if len(references) < len(payload.get("images", [])):
        warnings.append("A referenced diagram is no longer available.")
    for ref in references:
        if ref.get("inline_url"):
            ref["markdown"] = image_markdown(ref, ref["inline_url"])
            delivered.append(ref)
            continue
        try:
            raw, current = await image_bytes(ref["doc_id"], ref["figure_id"], groups, metadata_store, ref.get("variant", "preview"))
            size = 4 * ((len(raw) + 2) // 3)
            if used + size > settings.figure_mcp_max_mb * 1024**2:
                warnings.append("A diagram was omitted because the image response limit was reached.")
                continue
            used += size
            blocks.append(ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType="image/png"))
            delivered.append({**current, "evidence_id": ref.get("evidence_id", ""),
                              "evidence_ids": ref.get("evidence_ids", [])})
        except (FileNotFoundError, OSError, ValueError):
            warnings.append("A referenced diagram is no longer available.")
    payload["images"] = delivered
    if any(ref.get("inline_url") for ref in delivered):
        from src.citations import render_citations
        canonical = payload.get("answer_with_evidence_ids")
        if canonical is not None:
            illustrated = inline_images(canonical, delivered)
            payload["answer_with_evidence_ids"] = illustrated
            for key in ("answer", "summary", "comparison"):
                if key in payload:
                    payload[key] = render_citations(illustrated, payload.get("citations", []))
        diagram_markdown = "\n\n".join(ref["markdown"] for ref in delivered if ref.get("inline_url"))
        instructions = ("Only embed the diagrams in the images list below. Copy each complete supplied markdown "
            "line exactly, including its caption, URL and closing parenthesis, beside the paragraph discussing that diagram. "
            "Do not invent another figure, edit a token, escape the parentheses, or wrap the URL in another Markdown link. "
            "Citation text mentioning other figures does not provide an image URL. To show a different figure, first "
            "retrieve it with tool_search_diagrams/tool_get_diagram. Never construct an image URL from a document or figure ID. "
            "Do not move diagrams to a separate gallery or redraw them. URLs expire at each image's expires_at timestamp.")
        # Put the small, exact-copy image catalog before the larger evidence body.
        payload = {"display_instructions": instructions, "diagram_markdown": diagram_markdown, **payload}
    payload["warnings"] = warnings
    return ToolResult(content=[TextContent(type="text", text=json.dumps(payload)), *blocks], structured_content=payload)


def preview_html(images):
    import html
    result = []
    for ref in images:
        url = ref["content_url"].replace("/api/v1/documents/", "/admin/api/figure-documents/", 1)
        label = ref["caption"] or f"{ref['filename']} — {ref['figure_id']}"
        if ref.get("page"):
            label += f" (page {ref['page']})"
        if ref.get("slide"):
            label += f" (slide {ref['slide']})"
        notices = " ".join(ref.get("render_warnings", []))
        if notices:
            label += ". " + notices
        result.append(f'<figure><a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener"><img loading="lazy" src="{html.escape(url, quote=True)}" alt="{html.escape(label, quote=True)}"></a><figcaption>{html.escape(label)}</figcaption></figure>')
    return "".join(result)
