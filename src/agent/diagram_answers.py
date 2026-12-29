"""Source-derived Mermaid component views for native Visio evidence."""
import re

MERMAID = re.compile(r'\bmermaid\b', re.I)
# As many pictures as may be found, how many of them the answer is given, and how well
# one has to fit, from 0 to 1, to be the one that was asked for.
_FOUND, _GIVEN, _FIT = 20, 5, .1
# A request of only these words points at something said before.
_POINTING = set('this that it the these those same one last previous diagram drawing figure picture image page '
                'now please draw show again also too me'.split())


def _wanted(question, caption):
    """Pages on how to edit the drawing itself are only wanted if the question is about that."""
    return (not (caption or '').lower().startswith('resources:')
            or re.search(r'\b(?:resources|fonts?|logos?|accessibility|colou?rs?)\b', question, re.I))


async def picture_to_draw(state, vector_store, metadata_store):
    """The passages of the stored pictures that fit a Mermaid request best, and which one it is about.

    The scores of the search don't tell the pages of a drawing apart, because their passages
    also repeat the summary of the file. So more pictures are searched for, and the question is
    compared with the title and labels of each. The second value is (doc_id, figure_id), or ()
    if no picture clearly fits, or None if they can't be compared.
    """
    from src.agent.state import chunk_key
    from src.agent.strategies.technical import retrieval_question, retrieval_subject
    from src.figures import service
    question = state['question']
    # A follow-up can say it all by itself, or only together with the earlier questions.
    wordings = list(dict.fromkeys([retrieval_subject(question), retrieval_question(state)]))
    if not set(re.findall(r'\w+', wordings[0].lower())) - _POINTING:
        wordings = wordings[-1:]
    passages = {}
    for wording in wordings:
        for c in await service.search_chunks(
                wording, state.get('user_groups', []), vector_store, metadata_store, top_k=_FOUND,
                allowed_doc_ids=state.get('allowed_doc_ids'), dataset_id=state.get('dataset_id', 0)):
            passages.setdefault((c.metadata.doc_id, c.metadata.figure_id), {})[chunk_key(c)] = c
    records = {(r['doc_id'], r['figure_id']): r for r in await metadata_store.list_figures(list({doc for doc, _ in passages}))}
    pictures = [key for key in passages if key in records and _wanted(question, records[key].get('caption'))]

    def given(keys):
        return [c for key in keys[:_GIVEN] for c in passages[key].values()]
    if not pictures:
        return [], None
    texts = [{'filename': next(iter(passages[key].values())).metadata.filename,
              **{name: records[key].get(name) or '' for name in ('caption', 'source_text', 'description')}} for key in pictures]
    scores = [await service.compare(wording, texts, vector_store) for wording in wordings]
    if not all(scores):
        return given(pictures), None
    fits = {key: max(fit) for key, fit in zip(pictures, zip(*scores))}
    best = max(fits.values())

    def rank(key):
        # Of pages that fit about equally, the one whose title is in the question, the longest title first.
        title = (records[key].get('caption') or '').strip()
        named = title and fits[key] >= best / 2 and re.search(rf'(?<!\w){re.escape(title)}(?!\w)', question, re.I)
        return (-len(title) if named else 0, -fits[key])
    pictures.sort(key=rank)
    return given(pictures), pictures[0] if best >= _FIT else ()


def native_mermaid_answer(state, pack):
    """Offer a bounded component view without inventing network relationships.

    This intentionally does not reverse-engineer topology from icon positions or
    drawing groups. A group of shapes is not proof of network containment.
    """
    from src.agent.profiles import profile_for_state
    question = state.get('question', '')
    if not MERMAID.search(question):
        return None
    # Explicit multi-page/connection requirements need normal synthesis/policy.
    if re.search(r'\b(?:compare|all|every|exact|connections?|flows?|arrows?|directions?)\b', question, re.I):
        return None
    profile = profile_for_state(state)
    if profile and profile.insufficient_evidence != 'partial':
        return None
    candidates = [c for c in pack.citations if c.figure_id and c.source_kind == 'document' and _wanted(question, c.caption)]
    chosen = state.get('picture_to_draw')
    if chosen is not None:
        # Without a Visio page that clearly fits, the model answers from all sources.
        candidates = [c for c in candidates if (c.doc_id, c.figure_id) == tuple(chosen)]
    if not candidates:
        return None
    # Name the chosen page rather than silently merge pages.
    first = max(candidates, key=lambda c: c.relevance)
    if chosen is None and pack.best_doc_id not in ('', first.doc_id):
        return None  # Another file fits the question better, so this page is not what was asked for.
    sources = [c for c in candidates if (c.doc_id, c.figure_id) == (first.doc_id, first.figure_id)]
    # Prefer the largest explicitly saved drawing group to omit page headings
    # and template instructions. This is graphical grouping, not network containment.
    grouped = {}
    for c in sources:
        for line in c.snippet.splitlines():
            m = re.fullmatch(r'Shape \d+ \(.*?\) in group (\d+): (.+)', line)
            if m and len(m[2]) <= 100:
                grouped.setdefault(m[1], set()).add(m[2])
    selected_group = max(grouped, key=lambda key: len(grouped[key])) if grouped else None
    if selected_group and len(grouped[selected_group]) < 4:
        selected_group = None
    nodes = {}
    seen_labels = set()
    used = []
    for c in sources:
        added = False
        for line in c.snippet.splitlines():
            match = re.fullmatch(r'Shape (\d+) \(.*?\)(?: in group (\d+))?: (.+)', line)
            if not match:
                continue
            sid, group, label = match.groups()
            if selected_group and group != selected_group:
                continue
            # Long prose is better left in the cited passage, not a diagram node.
            if (len(label) > 100 or len(nodes) >= 40 or sid in nodes
                    or label in seen_labels or label.lower().startswith('lorem ipsum')):
                continue
            nodes[sid] = label
            seen_labels.add(label)
            added = True
        if added:
            used.append(c)
    if not nodes:
        return None
    def literal(label):
        # Mermaid entity syntax keeps source labels from becoming diagram code.
        return ''.join(f'#{ord(ch)};' if not (ch.isalnum() or ch in ' -_.,:()/') else ch for ch in label)
    code = 'flowchart TB\n' + '\n'.join(f'    S{sid}["{literal(label)}"]' for sid, label in nodes.items())
    refs = ' '.join(f'[{c.evidence_id}]' for c in used)
    from src.citations import citation_label
    from html import escape
    label = re.sub(r'([\\`*_{}\[\]!|])', r'\\\1', escape(citation_label(first), quote=False))
    caption = re.sub(r'([\\`*_{}\[\]!|])', r'\\\1', escape(first.caption or first.figure_id, quote=False))
    answer = (f'Here is a simplified **component view** of **{caption}** from {label}. '
              f'It uses {len(nodes)} distinct labels from the saved native Visio page evidence. {refs}\n\n'
              f'```mermaid\n{code}\n```\n\n'
              'This is a partial view of one page, not an exact redraw. Lines, arrowheads and network containment '
              'are not reconstructed here; drawing groups and label proximity alone do not establish traffic flow. '
              'Use the original diagram for the full layout and connections.')
    return {'answer': answer, 'citations': used, 'warnings': pack.warnings + [
        'Mermaid component view: network connections and arrow direction are not reconstructed.'], 'response_kind': 'answer'}
